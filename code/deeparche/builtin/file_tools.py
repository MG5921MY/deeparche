"""
DeepArche 内置文件工具模块

本模块提供 DeepArche 的内置文件工具。

设计原理：
- 文件读写**保真**（2026-10-03 根本修复）：编码/换行/BOM 由 `builtin/file_io.py`
  单源处理——读严格解码（不可保真 ⇒ 可见拒绝）、写按原文件事实复原
  （编码/换行/BOM 三者不丢）、原子落盘（独占临时名 + fsync + os.replace）。
  三端一致：不读 locale、不试 latin-1、新文件统一 UTF-8 + LF。
- 文件读取：支持分页读取（首行同样受预算约束）；目录读取（条目列表，子目录带 / 后缀）
- 文件写入：覆盖已有内容（目标已存在 ⇒ 保持其编码与换行风格）
- 文件编辑：精确匹配替换（匹配在 LF 语义空间；写回保真）
- 内容搜索：内置正则（任何环境可用，零外部依赖）
- 文件名查找：glob 模式匹配（内置——skip_dirs 只看工作区相对段）

核心组件：
- read：读取文件/目录内容
- write：写入文件
- edit：编辑文件
- grep：内容搜索
- glob：文件名查找

安全性（参考 legacy workspace.py + opencode external-directory——
2026-08-19 注释修正：路径管控已上移安全策略层——工具内不再拒绝——
工作区外访问由策略审批——见 _normalize_path docstring）：
- 只读保护路径（.git/.env）禁止写入/编辑
- 搜索跳过 .git/node_modules 等目录（skip_dirs 可经配置扩展）

使用场景：
- 读取文件内容
- 写入文件
- 编辑文件
- 内容搜索
- 文件名查找
"""

from __future__ import annotations

import fnmatch
import os
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from deeparche.core.errors import (
    SANDBOX_BLOCKED,
    TOOL_CRASH,
    ToolError,
)
from deeparche.core.tools import ToolRegistry
from deeparche.builtin.file_io import (
    FidelityError,
    normalize_text_encodings,
    read_text,
    write_text,
)
from deeparche.builtin.ignore_rules import IgnoreRules, load_ignore_rules
from deeparche.builtin.limits import ToolLimits, resolve_limit
from deeparche.builtin.output_store import store_preview

# 内置默认跳过的目录（通用启发式——产品/项目级目录经 [tools.file] skip_dirs 追加）
SKIP_DIRS = {".git", "node_modules", "__pycache__", ".venv", "venv", "dist", "build"}

# 内置默认跳过的敏感文件（密钥/凭证——搜索不应把密钥内容带进模型上下文）
SKIP_FILES = {".env", ".env.local", ".env.production"}

# 过滤状态单源（DEC-000135——file_glob/file_grep 共用同一口径）：
# 单行末尾状态，不主动换行、不扩成多行 warning；资源增长提醒只在默认过滤
# 开启时出现，no_ignore 只陈述已绕过/仍生效的过滤器。
_FILTER_STATUS_DEFAULT = (
    "过滤=默认｜ignore/hidden/skip_dirs/skip_files 生效｜结果可能不完整"
    "｜关闭过滤可能显著增加结果｜可 retry no_ignore=true")
_FILTER_STATUS_DEFAULT_EMPTY = (
    "过滤=默认｜ignore/hidden/skip_dirs/skip_files 生效｜目标可能被过滤"
    "｜关闭过滤可能显著增加结果｜可 retry no_ignore=true")
_FILTER_STATUS_NO_IGNORE = (
    "过滤=no_ignore｜ignore/hidden 已绕过｜skip_dirs/skip_files 仍生效")


def _filter_status(no_ignore: bool, *, empty: bool = False) -> str:
    """过滤状态片段（单源：file_glob/file_grep 共用）。"""
    if no_ignore:
        return _FILTER_STATUS_NO_IGNORE
    return _FILTER_STATUS_DEFAULT_EMPTY if empty else _FILTER_STATUS_DEFAULT


def _expand_braces(pattern: str) -> list[str]:
    """花括号展开（{a,b,c} → 多个模式——file_glob/file_grep 单源共用）。

    2026-08-19 C16：此前 replace 成括号/竖线的 hack 使 {ts,tsx} 变成字面量
    永不匹配——现为真展开——支持多个花括号组与嵌套。未闭合/无花括号保持
    原样（无展开即单元素返回）。
    """
    out = [pattern]
    while True:
        new: list[str] = []
        expanded = False
        for p in out:
            m = re.search(r"\{([^{}]*)\}", p)
            if not m:
                new.append(p)
                continue
            expanded = True
            prefix, suffix = p[:m.start()], p[m.end():]
            for alt in m.group(1).split(","):
                new.append(prefix + alt + suffix)
        out = new
        if not expanded:
            break
    return out

# 工作区“发现扫描”统一默认（repo_map / code_index 共用；file_read/memory_docs 不套用）
SCAN_SKIP_DIRS = frozenset(SKIP_DIRS | {".mypy_cache", ".pytest_cache"})
SCAN_IGNORE_FILES = (".gitignore",)


@dataclass(frozen=True)
class WorkspaceScanPolicy:
    """工作区发现扫描单源（目录剪枝先于遍历，max_files 计最终候选）。"""

    work_dir: Path
    skip_dirs: frozenset[str]
    skip_files: frozenset[str]
    ignore_rules: IgnoreRules
    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    no_ignore: bool = False


def load_scan_policy(
        work_dir: str | os.PathLike[str], cfg: dict | None = None, *,
        fixed_skip_dirs: Any = SCAN_SKIP_DIRS,
        fixed_skip_files: Any = SKIP_FILES,
        default_ignore_files: tuple[str, ...] = SCAN_IGNORE_FILES,
        text_encodings: tuple[str, ...] = (),
) -> WorkspaceScanPolicy:
    """把调用方的 `[tools.*]` 配置编译成扫描策略（不读产品配置）。

    `text_encodings` = product 解析 `[tools.file].text_encodings` 后显式注入
    （ignore 文件与搜索目标共用同一编码策略；builtin 不读 TOML）。
    """
    cfg = cfg if isinstance(cfg, dict) else {}
    mode = str(cfg.get("skip_dirs_mode", "extend") or "extend").strip().lower()
    if mode not in ("extend", "replace"):
        raise ValueError(
            f"skip_dirs_mode 只能是 extend | replace，实际 {mode!r}")
    user_dirs = cfg.get("skip_dirs") or []
    if not isinstance(user_dirs, (list, tuple)):
        raise ValueError("skip_dirs 必须是字符串列表")
    if mode == "replace":
        dirs = frozenset(str(x) for x in user_dirs)
    else:
        dirs = frozenset(str(x) for x in fixed_skip_dirs) | frozenset(
            str(x) for x in user_dirs)
    user_files = cfg.get("skip_files") or []
    if not isinstance(user_files, (list, tuple)):
        raise ValueError("skip_files 必须是字符串列表")
    files = frozenset(str(x) for x in fixed_skip_files) | frozenset(
        str(x) for x in user_files)
    include = cfg.get("include") or []
    exclude = cfg.get("exclude") or []
    for name, values in (("include", include), ("exclude", exclude)):
        if not isinstance(values, (list, tuple)) or not all(
                isinstance(x, str) for x in values):
            raise ValueError(f"{name} 必须是字符串列表（glob）")
    raw_ignore = cfg.get("ignore_files", default_ignore_files)
    if isinstance(raw_ignore, str):
        raw_ignore = (raw_ignore,)
    if not isinstance(raw_ignore, (list, tuple)):
        raise ValueError("ignore_files 必须是字符串列表")
    no_ignore = bool(cfg.get("no_ignore", False))
    rules = (IgnoreRules.empty() if no_ignore
             else load_ignore_rules(work_dir,
                                    tuple(str(x) for x in raw_ignore),
                                    text_encodings=text_encodings))
    return WorkspaceScanPolicy(
        work_dir=Path(work_dir).resolve(), skip_dirs=dirs,
        skip_files=files, ignore_rules=rules, include=tuple(include),
        exclude=tuple(exclude), no_ignore=no_ignore)


def iter_workspace_files(
        root: str | os.PathLike[str], policy: WorkspaceScanPolicy, *,
        accept: Any = None, exclude_roots: Any = (),
        max_files: int = 0):
    """遍历最终候选；目录 skip/ignore 剪枝，include/exclude 在文件上。

    `max_files` 在 accept/include/exclude/ignore 全部通过后才计数——忽略树
    不会消耗配额。yield 绝对 Path。
    """
    root_path = Path(root).resolve()
    work = policy.work_dir
    excluded = {Path(p).resolve() for p in exclude_roots}

    def _rel(path: Path) -> str:
        try:
            return path.resolve().relative_to(work).as_posix()
        except ValueError:
            return path.resolve().as_posix()

    def _matched(path: Path) -> bool:
        rel = _rel(path)
        if policy.include and not any(
                path.match(g) or Path(rel).match(g) for g in policy.include):
            return False
        return not any(path.match(g) or Path(rel).match(g)
                       for g in policy.exclude)

    count = 0
    for current, dirs, files in os.walk(root_path):
        current_path = Path(current)
        if current_path.resolve() in excluded:
            dirs[:] = []
            continue
        dirs[:] = sorted(
            d for d in dirs
            if d not in policy.skip_dirs
            and not (current_path / d).is_symlink()
            and (current_path / d).resolve() not in excluded
            and not policy.ignore_rules.is_ignored(
                _rel(current_path / d)))
        for name in sorted(files):
            if name in policy.skip_files:
                continue
            path = current_path / name
            if path.is_symlink() or policy.ignore_rules.is_ignored(_rel(path)):
                continue
            if not _matched(path):
                continue
            if accept is not None and not accept(path):
                continue
            yield path
            count += 1
            if max_files and count >= max_files:
                return


# 内置默认写保护路径（对齐 legacy workspace.py readonly_paths；toml 可扩展）
READONLY_PATHS = (".git", ".env")

# 结果/文件字节上限已单源至 builtin/limits.py（2026-09-13——禁止散点）


# ignore 语义已抽为**单源模块** `deeparche.builtin.ignore_rules`（2026-10-03）：
# 补齐 `**` / 前导锚定 / 目录语义 / 字符类 / 转义，并支持 `no_ignore` 显式绕过
# （旧实现是 fnmatch 子集——会"该忽略的没忽略"与"不该忽略的被忽略"）。
# 消费方：file_grep / file_glob（本模块）与 file_search（第 3 组抽层）。


def safe_relpath(path: str, start: str | None = None) -> str:
    """相对路径；**跨盘 / 异常 ⇒ 回退绝对路径**（永不抛）。

    2026-10-12（实测缺陷修复）：`os.path.relpath` 在 Windows 上**跨盘抛
    `ValueError`**（`path is on mount 'C:', start on mount 'E:'`）⇒ 此前
    `file_edit` 写 `C:\\…` 而工作区在 `E:\\…` 时**直接被拒**（不是策略拒绝，是异常）。
    本模块的展示/匹配类逻辑统一走本函数（同层模块可直接 import 复用）。
    """
    try:
        return os.path.relpath(path, start) if start is not None else os.path.relpath(path)
    except ValueError:
        return os.path.abspath(path)


def is_within(path: str, root: str) -> bool:
    """`path` 是否在 `root` 之下（**跨盘安全**——跨盘 ⇒ False，不抛）。

    用途：写前检查（"只读路径"是**工作区相对**语义 ⇒ 跨盘路径必然不在工作区内）。
    """
    try:
        rel = os.path.relpath(path, root)
    except ValueError:
        return False
    return not (rel == os.pardir or rel.startswith(os.pardir + os.sep)
                or os.path.isabs(rel))


class ToolPathResolver:
    """工具路径单一基准：相对 path 锚 work_dir，绝不锚进程 cwd。

    - `resolve_input(path)`：绝对 path 显式保留；相对 path = work_dir/path；
    - `display_path(path, base)`：展示/输出相对扫描根（跨盘时回退绝对路径）。
    """

    def __init__(self, work_dir: str | os.PathLike[str] | None = None) -> None:
        self.work_dir = os.path.realpath(str(work_dir or "."))

    def resolve_input(self, path: str | None = ".") -> str:
        text = str(path or ".").strip() or "."
        if os.path.isabs(text):
            return os.path.realpath(text)
        return os.path.realpath(os.path.join(self.work_dir, text))

    def display_path(self, path: str | os.PathLike[str],
                     base: str | os.PathLike[str] | None = None) -> str:
        root = os.path.realpath(str(base or self.work_dir))
        try:
            return os.path.relpath(os.path.realpath(str(path)), root)
        except ValueError:
            return os.path.realpath(str(path))


def _normalize_path(work_dir: str, path: str) -> str:
    """解析并规范化路径（realpath join，防路径遍历）。

    设计说明（对齐 Codex permission-in-call-layer）：
    - 工作区外访问的管控已上移到安全策略层（SafetyPolicy external_path_default，
      工具执行前审批——见 core/safety.py 与工具 path_args 声明），工具内不再拒绝
    - 本函数仅做规范化（真实路径解析，Windows 8.3 短路径名），不做工作区校验

    Args:
        work_dir: 工作目录（相对路径解析基准）
        path: 用户提供的路径

    Returns:
        规范化后的绝对路径
    """
    return ToolPathResolver(work_dir).resolve_input(path)


def _check_readonly(work_dir: str, full_path: str, path: str, readonly: tuple[str, ...]) -> None:
    """写操作检查只读路径（.git/.env 等内置 + toml readonly_paths 扩展）。

    设计原理（参考 legacy workspace.py）：
    - 敏感路径（.git 目录、.env 密钥文件）禁止写入/编辑
    - 相对路径匹配，防止不同写法绕过（如 ".\\env"）

    Args:
        work_dir: 工作目录
        full_path: 规范化绝对路径
        path: 用户提供的路径（用于报错信息）
        readonly: 只读保护路径列表（内置 + 扩展）

    Raises:
        PermissionError: 路径在只读保护中
    """
    # 跨盘安全（2026-10-12 实测缺陷修复）：`os.path.relpath` 在 Windows 上**跨盘抛
    # ValueError**（"path is on mount 'C:', start on mount 'E:'"）⇒ 此前 `file_edit`
    # 写 C:\… 而工作区在 E:\… 时**直接被拒**（不是策略拒绝，是异常）。
    # 只读清单是**工作区相对**语义 ⇒ 工作区外（含跨盘）不可能命中 ⇒ 直接返回；
    # 越界本身由安全策略层管控（`external_path_default`）。
    root = os.path.realpath(work_dir)
    if not is_within(full_path, root):
        return
    rel = safe_relpath(full_path, root)
    rel_lower = rel.lower().replace("\\", "/")
    for ro in readonly:
        if rel_lower == ro or rel_lower.startswith(ro + "/"):
            raise PermissionError(f"Access denied: {path} is in readonly path '{ro}'")


def _near_miss_hint(path: str, content: str, old_string: str, label: str) -> str:
    """`old_string` 未命中时的**近错提示**（2026-10-03——**仅提示，绝不自动应用**）。

    为什么只提示不改：静默降级（用最宽松规则命中并应用）会把编辑落到**错误位置**，
    diff 看起来成功、回归极难发现——参考项目里 codex `seek_sequence` / Zoo-Code
    的做法属此类，而 aider 恰恰把"模糊匹配"这段 `return` 掉禁用。我们的铁律
    （不静默降级）要求：**猜疑可以给出，动作必须由模型决定**。

    做法：在受限窗口内用 `difflib` 找与 `old_string` 首行最相近的行（阈值 0.6），
    给出其行号、原文与相似度——模型据此**一次改对**，省掉"失败→重读→再改"两轮。
    对标 aider `find_similar_lines`（真实相似行 + 上下文）。
    """
    import difflib

    target = old_string.split("\n")[0].strip()
    lines = content.split("\n")
    best_i, best_ratio = -1, 0.0
    if target:
        for i, ln in enumerate(lines[:4000]):        # 窗口上限：大文件不卡顿
            ratio = difflib.SequenceMatcher(None, target, ln.strip()).ratio()
            if ratio > best_ratio:
                best_i, best_ratio = i, ratio
    head = (f"old_string not found in {path}"
            f"（匹配按 LF 语义；文件事实：{label}）——未改动任何内容")
    if best_i >= 0 and best_ratio >= 0.6:
        got = lines[best_i]
        return (f"{head}\n最接近的是第 {best_i + 1} 行（相似度 {best_ratio:.2f}）：\n"
                f"{best_i + 1:>6}\t{got}\n"
                "提示：请用**文件中的实际文本**作为 old_string（注意空白/换行差异）")
    return head + "；未找到相近内容——建议先 read 确认原文再改"


def list_tree(work_dir: str, path: str = ".", *, depth: int = 1,
              max_entries: int = 2000,
              ignore_files: list[str] | None = None,
              text_encodings: tuple[str, ...] = ()) -> dict[str, Any]:
    """目录树**只读投影**（单层/多层；UI 面板用——不是新能力）。

    W-UI10（2026-09-29）：WebUI「Files」面板的唯一数据源。与 `file_glob`
    **同一套 ignore 语义**（`ignore_rules` 单源）与
    **同一套路径规范化**（`_normalize_path`）——一条实现，两个信封。

    与工具层的一处**有意差异**（安全面）：工具层允许越界访问（由审批层
    管控，见 `_normalize_path` docstring），而本函数供**无审批闸门**的
    展示层调用 → **强制工作区包含**，越界即抛 ValueError（fail-visible）。

    参数：
        work_dir: 工作目录（树根）
        path: 相对工作目录的起始路径（"." = 根）
        depth: 展开层数（1 = 只列直接子项；≥2 递归——受 max_entries 限）
        max_entries: 返回条目上限（超出置 truncated=True——不静默截断）
        ignore_files: 忽略文件名（如 [".gitignore"]；None = 不启用）
        text_encodings: 文件文本编码策略（`[tools.file].text_encodings`
            由 product 解析后注入；ignore 文件与内容读取共用）

    返回：
        {"path": 相对路径, "parent": 上级相对路径|None,
         "entries": [{"name","path","type":"dir|file","size"}],
         "truncated": bool, "depth": int}

    异常：
        ValueError: 路径越界（工作区外）或不可读
    """
    root = os.path.realpath(work_dir)
    full = _normalize_path(work_dir, path)
    if full != root and not full.startswith(root + os.sep):
        raise ValueError("路径越界（工作区外）")
    if not os.path.isdir(full):
        raise ValueError("不是目录")
    rules = load_ignore_rules(work_dir, tuple(ignore_files or []),
                              text_encodings=text_encodings)
    rel_base = safe_relpath(full, root).replace("\\", "/")
    entries: list[dict[str, Any]] = []
    truncated = False

    def walk(cur: str, level: int) -> None:
        nonlocal truncated
        try:
            names = sorted(os.scandir(cur), key=lambda e: e.name)
        except OSError as exc:
            raise ValueError(f"目录不可读: {exc}") from exc
        for ent in names:
            if truncated:
                return
            rel = safe_relpath(ent.path, root).replace("\\", "/")
            if rules.is_ignored(rel):
                continue
            is_dir = ent.is_dir(follow_symlinks=False)
            if len(entries) >= max_entries:
                truncated = True
                return
            size = 0
            if not is_dir:
                try:
                    size = int(ent.stat().st_size)
                except OSError:
                    size = 0          # 扫描期间消失——可见地记 0（不中断整棵树）
            entries.append({
                "name": ent.name,
                "path": rel,
                "type": "dir" if is_dir else "file",
                "size": size,
            })
            if is_dir and level > 1:
                walk(ent.path, level - 1)

    if depth <= 1:
        walk(full, 1)
    else:
        walk(full, depth)
    # 目录在前，其后按名称（UI 稳定序）
    entries.sort(key=lambda e: (e["type"] != "dir", e["name"].lower()))
    parent = None
    if rel_base not in (".", ""):
        parent = os.path.dirname(rel_base).replace("\\", "/") or "."
    return {"path": "." if rel_base in ("", ".") else rel_base,
            "parent": parent, "entries": entries,
            "truncated": truncated, "depth": max(1, int(depth))}


def register_file_tools(
    registry: ToolRegistry,
    work_dir: str = ".",
    *,
    file_config: dict | None = None,
    media_exts: frozenset[str] | None = None,
    dump_dir: str | None = None,
    limits: ToolLimits | None = None,
) -> None:
    """注册所有文件工具到注册表。

    过滤列表设计（对齐 opencode ripgrep 文件驱动语义；教学/开发者友好）：
    - 内置默认（SKIP_DIRS/SKIP_FILES/READONLY_PATHS）作为默认值
    - toml [tools] 节两种模式（每项独立）：
        extend  （默认）：内置默认 + 配置追加
        replace ：配置完全覆盖（空列表 = 清空——如教学演示搜索 .env）
    - 配置键：
        skip_dirs / skip_files —— 搜索/查找跳过
        readonly_paths —— 写保护路径
        *_mode —— "extend"（默认）| "replace"
        ignore_files —— 忽略文件列表（gitignore 语法，如 .gitignore）
        media_exts —— 媒体编码启用范围（file_read 编码判定；配置在 [tools.media]）

    Args:
        registry: 工具注册表
        work_dir: 工作目录
        file_config: [tools.file] 子表配置（None = 仅内置默认）
        media_exts: 启用的媒体扩展名集合（None = 内置全部；
            由编排层解析 [tools.media] media_exts 配置后传入）
        dump_dir: 超预算结果落盘目录（None = 可见截断——装配方注入）
        limits: 工具默认值（None = ToolLimits() 单源默认）
    """
    cfg = file_config or {}
    lim = limits or ToolLimits()

    def _merge(base, key: str) -> list:
        """按 mode 合并：extend = 内置+追加；replace = 配置完全覆盖（可为空=清空）。"""
        mode = cfg.get(f"{key}_mode", "extend")
        extra = list(cfg.get(key) or [])
        if mode == "replace":
            return extra
        return list(base) + extra

    skip_dirs = _merge(SKIP_DIRS, "skip_dirs")
    skip_files = _merge(SKIP_FILES, "skip_files")
    readonly = tuple(_merge(READONLY_PATHS, "readonly_paths"))
    # presence 权威：已解析配置中的键存在即使用其值（[] = 显式空）；
    # 只有键缺失（直接调用 builtin）才用 builtin 默认 .gitignore。
    if "ignore_files" in cfg:
        raw_ignore = cfg.get("ignore_files")
        if not isinstance(raw_ignore, (list, tuple)):
            raise ValueError(
                "[tools.file] ignore_files 必须是字符串数组（[] = 显式清空）")
        ignore_files = [str(x) for x in raw_ignore]
    else:
        ignore_files = [".gitignore"]
    # 文本编码白名单（[tools.file] text_encodings——UTF-8 家族之外的**显式声明**；
    # 空 = 只认 UTF-8 家族。**不做 locale 推断**：同一文件在 Linux/Windows/macOS
    # 三端行为一致——这是"语义一致"的硬要求，locale 方案会让解码结果随机器变）。
    # 校验/归一单源在 file_io.normalize_text_encodings：直接调用 builtin 时
    # 非法类型/未知 codec 也必须 fail-visible，不能静默接受。
    # 先于 ignore 加载校验/注入：ignore 文件与搜索目标共用同一编码策略。
    text_encodings = normalize_text_encodings(cfg.get("text_encodings"))
    ignore_rules = load_ignore_rules(work_dir, tuple(ignore_files),
                                     text_encodings=text_encodings)
    # 媒体编码启用范围（编排层解析 [tools.media] media_exts 配置传入；None = 内置全部）
    media_exts = media_exts
    # 隐藏文件/目录默认跳过（对齐 rg 默认）；但用户显式 `skip_files_mode="replace"`
    # （＝明确接管过滤列表）时**让位**——尊重显式意图（教学场景可搜 `.env`）；
    # `no_ignore=true` 亦放开（见 F7）。
    skip_hidden = cfg.get("skip_files_mode") != "replace"

    @registry.register(
        name="read",
        description=(
            "读取文件或目录。文件：支持 offset/limit 分页（默认 500 行；"
            "limit<=0 = 全部行），每行带**行号前缀**（line_numbers 默认 true；"
            "行号仅供定位，**不要**写进 edit 的 old_string）；"
            "页脚给出总行数、续读 offset 与编码/换行/大小事实。"
            "文本按**原文件编码**解码（UTF-8 家族；其它编码需在 [tools.file] "
            "text_encodings 声明），二进制文件**可见拒绝**。"
            "目录：返回当前层真实条目（子目录带 / 后缀）；"
            "这是用户显式列举，不应用 .gitignore/skip_dirs/hidden/skip_files 过滤；"
            "需要按 ignore 语义递归查找文件名时用 glob。"
            "媒体文件（图片/音频/视频，如 .png/.jpg/.jpeg/.gif/.webp/.bmp/.mp3/.wav/.flac/"
            ".m4a/.ogg/.mp4/.mov/.avi/.wmv）自动编码进上下文供模型直接分析——"
            "用户给出媒体路径时直接调用本工具读取即可，无需 shell/浏览器等间接方式。"
            "大文件查找内容用 grep。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件或目录路径"},
                "offset": {"type": "integer", "description": "起始行号（从1开始，默认1）"},
                "limit": {"type": "integer", "description": "读取行数（默认 500；<=0 = 全部行）"},
                "line_numbers": {"type": "boolean",
                                 "description": "是否给每行加行号前缀（默认 true）；"
                                                "行号仅供**定位/引用**，不要写进 edit 的 old_string"},
            },
            "required": ["path"],
        },
        read_only=True,
        path_args=("path",),  # 工作区外路径由安全策略审批（external_path_default）
        # 2026-08-25（权限内核 v3）：path 参数 → fs 资源（越界默认 ask）
        resource_args={"path": "fs"},
    )
    def file_read(path: str, offset: int = 1, limit: int | None = None,
                  line_numbers: bool = True) -> str:
        """读取文件或目录内容。

        设计原理（对齐 opencode read；2026-09-13 默认开放）：
        - 文件：分页读取（offset/limit，默认 500 行；limit<=0 = 全部行）；
          页脚给出总行数与续读 offset；切片自限在结果预算内（页脚不被截断）
        - 目录：列出条目（子目录带 / 后缀），不递归
        - 媒体文件（启用列表内扩展名）：编码进上下文（工作区外访问由安全策略管控）

        Args:
            path: 文件或目录路径
            offset: 起始行号（从1开始，默认1）
            limit: 读取行数（默认 500；<=0 = 全部行）

        Returns:
            文件内容（含分页页脚）或目录条目列表
        """
        from deeparche.core.media import EXT_TO_MIME, mime_for_path
        # 媒体判定：启用列表（media_exts 配置）内的扩展名 → 编码；
        # 否则按文本/目录处理（外部访问由安全策略审批，工具内不再拒绝）
        # 2026-08-13（第四轮审计 P1-9）：media_exts 空集语义反转——此前
        # `not media_exts or ...` 使空集短路为"全启用"（与 core/media.py 文档
        # "空 = 不再编码任何媒体"相反）。修正三态：None = 全启用（默认）/
        # 空集 = 禁用 / 非空 = 白名单。
        ext = os.path.splitext(path or "")[1].lower()
        media_mime = (EXT_TO_MIME.get(ext)
                      if media_exts is None or ext in media_exts else None)
        full_path = _normalize_path(work_dir, path)
        try:
            if os.path.isdir(full_path):
                # 目录：列出条目（子目录 / 后缀，对齐 opencode read 目录行为）；
                # 2026-11-13（OUT-000233）：目录复用文件读取的 offset/limit
                # 语义（offset 1-based、默认 read_default_lines 页大小），
                # 页脚给 total/继续 offset——不伪造不可知总量。
                # 显式目录列举：返回真实条目，不套 ignore/skip/hidden 过滤。
                names = sorted(
                    name + "/" if os.path.isdir(os.path.join(full_path, name))
                    else name
                    for name in os.listdir(full_path))
                total = len(names)
                if not names:
                    return "(空目录)"
                start = max(offset - 1, 0)
                if start >= total:
                    return (f"(offset={offset} 超出目录末尾——{path} 共 "
                            f"{total} 项；继续使用 offset<={total})")
                limit_value = resolve_limit(limit, lim.read_default_lines)
                end_limit = (total if limit_value <= 0
                             else min(start + limit_value, total))
                page = names[start:end_limit]
                more = end_limit < total
                footer = (f"\n[共 {total} 项——已显示 {start + 1}-{end_limit} 项"
                          + ("；继续读取：offset=" + str(end_limit + 1)
                             if more else "（目录末尾）")
                          + "]")
                return "\n".join(page) + footer
            # 媒体文件感知：图片/音频/视频返回结构化结果 {"text": 说明, "media": [媒体块]}——
            # 媒体块由 loop 挂到工具结果（合成 user 消息），序列化时按模型能力门控
            # （多模态模型 → 真媒体块；纯文本模型 → 占位）。模型自驱读取媒体，无需专用工具名
            if media_mime is not None:
                size_kb = os.path.getsize(full_path) / 1024
                # 编码/限额单源：core.media（2026-09-10——此前内联 read+encode+size）；
                # 上限经 `[tools.media] media_max_base64_mb` 可收紧（2026-10-19）
                from deeparche.core.media import (
                    exceeds_media_limit,
                    read_file_base64,
                )
                try:
                    b64 = read_file_base64(full_path)
                except OSError as exc:
                    raise ToolError(f"Error reading {path}: {exc}") from exc
                _max_mb = lim.media_max_base64_mb
                if exceeds_media_limit(b64, _max_mb):
                    return (f"（{os.path.basename(full_path)} 是媒体文件，大小超过 "
                            f"{_max_mb}MB（base64 编码后）限制，无法编码进上下文）")
                return {"text": f"=== {os.path.basename(full_path)} (媒体文件, {size_kb:.0f}KB) ===\n媒体已读取",
                        "media": [{"media_base64": b64, "media_path": os.path.abspath(full_path),
                                   "mime_type": media_mime}]}
            # 保真读（2026-10-03 根本修复）：编码探测（BOM/UTF-8/显式白名单）+
            # strict 解码 + 二进制可见拒绝——旧实现 utf-8+errors="replace" 会把
            # 非 UTF-8 文件静默读成替换字符（而模型据此回写即永久损坏）。
            # 展示面把换行归一为 `\n`（模型看到整洁文本），**落盘仍按原风格**
            # （见 file_edit/file_write）——页脚如实给出编码/换行事实。
            tf = read_text(full_path, encodings=text_encodings)
            lines = tf.text.replace("\r\n", "\n").splitlines(keepends=True)
            total = len(lines)
            start = max(offset - 1, 0)
            if start >= total:
                return (f"(offset={offset} 超出文件末尾——{path} 共 {total} 行；"
                        f"{tf.label}）")
            limit_value = resolve_limit(limit, lim.read_default_lines)
            end_limit = total if limit_value <= 0 else min(start + limit_value, total)
            # 预算自限（2026-09-13）：内容 + 页脚 ≤ result_budget——
            # 保证"怎么继续读"的页脚不会被内核截断吃掉。
            # 2026-10-03 修复：**首行同样受限**——旧条件 `if selected and ...`
            # 让首行无条件加入，10 万字符的单行文件会整行返回（实测 100034 字符
            # 远超预算 20000），预算形同虚设。
            budget = lim.result_budget
            head_budget = (max(0, budget - lim.read_footer_reserve)
                           if budget > 0 else 0)
            selected: list[str] = []
            used = 0
            end = start
            clipped = False
            for i in range(start, end_limit):
                body = lines[i]
                # 行号前缀（2026-10-03 默认开——模型可精确引用与定位，省掉
                # "读全文再自己数行"的往返；宽度自适应）
                shown = f"{i + 1:>6}\t{body}" if line_numbers else body
                if head_budget and used + len(shown) > head_budget:
                    if not selected:
                        shown = shown[:head_budget] + " …\n"   # 首行超预算 ⇒ 截断（可见）
                        selected.append(shown)
                        end = i + 1
                        clipped = True
                    break
                selected.append(shown)
                used += len(shown)
                end = i + 1
            more = end < total
            footer = (f"\n[共 {total} 行——已显示 {start + 1}-{end} 行"
                      + ("；继续读取：offset=" + str(end + 1) if more else "（文件末尾）")
                      + ("；该行超预算已截断" if clipped else "")
                      + f"；{tf.label}]")
            return "".join(selected) + footer
        except ToolError:
            raise
        except FidelityError as exc:
            # 无法保真（二进制/未知编码）⇒ 明确拒绝（不静默降级为替换字符）
            raise ToolError(str(exc)) from exc
        except Exception as exc:
            raise ToolError(f"Error reading {path}: {exc}") from exc

    @registry.register(
        name="write",
        description=(
            "写入文件（覆盖已有内容）。覆盖时**保持原文件的编码与换行风格**"
            "（原文件编码无法识别 ⇒ 拒绝覆盖，不损坏原文）；新建文件为 UTF-8 + LF。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径"},
                "content": {"type": "string", "description": "文件内容"},
                # 审批简述（2026-08-03——可选受控）：模型提供的调用目的，
                # 审批面板标注"（模型提供——仅供参考）"；函数体不消费
                "reason": {"type": "string", "description": "调用目的简述（可选，≤80 字）"},
            },
            "required": ["path", "content"],
        },
        writes_local=True,
        path_args=("path",),  # 工作区外路径由安全策略审批
        resource_args={"path": "fs"},
    )
    def file_write(path: str, content: str, reason: str | None = None) -> str:
        """写入文件。

        Args:
            path: 文件路径
            content: 文件内容
            reason: 调用目的简述（可选——审批面板展示参考，函数体不消费）

        Returns:
            操作结果
        """
        full_path = _normalize_path(work_dir, path)
        try:
            _check_readonly(work_dir, full_path, path, readonly)
            os.makedirs(os.path.dirname(full_path) or ".", exist_ok=True)
            # 保真覆盖（2026-10-03 根本修复）：目标已存在 ⇒ **沿用其编码/换行/BOM**
            # （旧实现固定 UTF-8 + 平台换行翻译 ⇒ 覆盖一次就把 GBK 变 UTF-8、
            # LF 变 CRLF）；不可保真（二进制/未知编码）⇒ **拒绝覆盖**——宁可不写，
            # 不静默破坏原文件。新文件 = UTF-8 + LF（三端一致、git 友好）。
            if os.path.exists(full_path):
                tf = read_text(full_path, encodings=text_encodings)
                # 回执必须用**写入结果**（实际 encoded bytes）而非读取快照的
                # size——tf 是操作前的事实，写入后文件已是新大小（2026-12-23）。
                new_size = write_text(full_path, content, encoding=tf.encoding,
                                      newline=tf.newline, bom=tf.bom)
                kept = (f"（保持 {tf.fidelity} · "
                        f"原 {tf.size}B → 新 {new_size}B）")
            else:
                write_text(full_path, content, encoding="utf-8", newline="\n")
                kept = "（新建：utf-8 · LF）"
            return f"Wrote {len(content)} chars to {path} {kept}"
        except ToolError:
            raise
        except FidelityError as exc:
            raise ToolError(f"拒绝覆盖 {path}：{exc}") from exc
        except Exception as exc:
            raise ToolError(f"Error writing {path}: {exc}") from exc

    @registry.register(
        name="edit",
        description=(
            "编辑文件。用 new_string 替换 old_string（精确匹配，且必须唯一）；"
            "匹配按 LF 语义（CRLF 文件同样可用），写回**保持原文件的编码与换行风格**。"
            "未命中时返回最相近的行与相似度（**仅提示**，不会自动改动文件）；"
            "多匹配时回出现行号；成功后附带变更行摘要（无需再读一遍确认）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "文件路径"},
                "old_string": {"type": "string", "description": "要替换的文本"},
                "new_string": {"type": "string", "description": "替换后的文本"},
                # 审批简述（2026-08-03——可选受控）：同 file_write/shell_execute
                "reason": {"type": "string", "description": "调用目的简述（可选，≤80 字）"},
            },
            "required": ["path", "old_string", "new_string"],
        },
        writes_local=True,
        path_args=("path",),  # 工作区外路径由安全策略审批
        resource_args={"path": "fs"},
    )
    def file_edit(path: str, old_string: str, new_string: str, reason: str | None = None) -> str:
        """编辑文件。

        设计原理：
        - 精确匹配：old_string 必须精确匹配
        - 唯一性：old_string 只能出现一次
        - 替换：用 new_string 替换 old_string

        Args:
            path: 文件路径
            old_string: 要替换的文本
            new_string: 替换后的文本
            reason: 调用目的简述（可选——审批面板展示参考，函数体不消费）

        Returns:
            操作结果
        """
        full_path = _normalize_path(work_dir, path)
        try:
            _check_readonly(work_dir, full_path, path, readonly)
            # 保真编辑（2026-10-03 根本修复）：读时 strict 解码（不可保真 ⇒ 拒绝），
            # 匹配在 **LF 语义空间**进行——模型给出的 old_string 无论用 LF 还是
            # CRLF 都能命中；落盘按**原文件**的编码/换行/BOM 复原（旧实现读
            # replace + 写平台翻译 ⇒ 一次编辑即损坏编码并改写整文件换行）。
            tf = read_text(full_path, encodings=text_encodings)
            content = tf.text.replace("\r\n", "\n")
            old_string = old_string.replace("\r\n", "\n")
            new_string = new_string.replace("\r\n", "\n")
            if not old_string:
                return f"old_string 不能为空（{path}）"
            count = content.count(old_string)
            if count == 0:
                # 业务性未命中 = **近错提示**（仅提示、绝不自动应用）——模型一次改对
                return _near_miss_hint(path, content, old_string, tf.label)
            if count > 1:
                first = old_string.split("\n")[0]
                hits = [str(i + 1) for i, ln in enumerate(content.split("\n"))
                        if first and first in ln][:8]
                return (f"old_string found {count} times in {path}"
                        f"（出现在这些行附近：{', '.join(hits) or '?'}——"
                        "请扩大 old_string 使其唯一，或用更长的上下文锚定）")
            new_content = content.replace(old_string, new_string, 1)
            new_size = write_text(full_path, new_content, encoding=tf.encoding,
                                  newline=tf.newline, bom=tf.bom)
            # 成功回执：给出**变更行 ±2 行摘要**（替代"改完再 file_read 确认"的往返）
            new_lines = new_content.split("\n")
            first_line = content.count("\n", 0, content.index(old_string)) + 1
            added = new_string.count("\n") + 1
            lo = max(0, first_line - 3)
            hi = min(len(new_lines), first_line + added + 1)
            excerpt = "\n".join(f"{i + 1:>6}\t{new_lines[i]}" for i in range(lo, hi))
            return (f"Replaced in {path} （第 {first_line} 行起 "
                    f"{old_string.count(chr(10)) + 1} 行 → {added} 行；"
                    f"保持 {tf.fidelity} · 原 {tf.size}B → 新 {new_size}B）\n"
                    f"{excerpt}")
        except ToolError:
            raise
        except FidelityError as exc:
            raise ToolError(f"拒绝编辑 {path}：{exc}") from exc
        except Exception as exc:
            raise ToolError(f"Error editing {path}: {exc}") from exc

    @registry.register(
        name="grep",
        description=(
            "内容搜索（内置正则，任何环境可用）。递归搜索目录内文件，"
            "支持 include/exclude 过滤（如 *.py、*.{ts,tsx}）。"
            "命中行格式 文件:行号:内容，上下文行格式 文件-行号-内容，块间以 -- 分隔；"
            "结果按路径与行号**稳定排序**。multiline=true 跨行匹配（如整块标签/结构）；"
            "literal=true 按字面量搜索（免手工转义）。"
            "需要看命中附近代码时直接用 before/after/context，**不要**再逐文件 read。"
            "大小写**默认敏感**（对齐 rg）；需要智能匹配时传 case=\"smart\""
            "（pattern 全小写⇒忽略大小写，含大写⇒按敏感）——"
            "每次结果末尾会回显**实际生效**的搜索状态。"
            "默认遵守工作区的 ignore 文件（由装配方配置，如 .gitignore）并跳过 "
            ".git/node_modules 等目录；需要连同被忽略的文件一起搜时传 no_ignore=true"
            "（同时不跳过隐藏项；skip_dirs 仍由配置决定）。"
            f"默认上限 {lim.grep_max_results} 条（max_results；0=不限）；"
            f"单文件默认上限 {lim.grep_file_max_bytes // (1024 * 1024)}MB"
            "（max_file_bytes；0=不限）——超限/不可解码文件跳过并**计数提示**。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "path": {"type": "string", "description": "搜索目录或文件路径"},
                "pattern": {"type": "string", "description": "正则表达式（如 log.*Error）"},
                "include": {"type": "string", "description": "文件名过滤（默认 *，如 *.py 或 *.{ts,tsx}）"},
                "exclude": {"type": "string", "description": "文件名排除（同 include 语法，如 *.min.js）"},
                "before": {"type": "integer", "description": "命中前显示行数（默认 0）"},
                "after": {"type": "integer", "description": "命中后显示行数（默认 0）"},
                "context": {"type": "integer",
                            "description": "命中前后各显示 N 行（默认 0；显式 before/after 优先）"},
                "multiline": {"type": "boolean",
                              "description": "true = 跨行匹配（. 匹配换行；默认 false 逐行）"},
                "literal": {"type": "boolean",
                            "description": "true = 按字面量搜索（不解释正则元字符；默认 false）"},
                "case": {"type": "string", "enum": ["exact", "smart"],
                         "description": "大小写：exact（默认——敏感，对齐 rg）| "
                                        "smart（智能——pattern 全小写⇒忽略大小写；含大写⇒按敏感）"},
                "no_ignore": {"type": "boolean",
                              "description": "true = 不读 ignore 文件、不跳过隐藏项"
                                             "（skip_dirs 仍由配置决定）；"
                                             "默认 false = 遵守过滤"},
                "files_only": {"type": "boolean",
                               "description": "true = 只返回命中的**文件路径**（去重；默认 false）"},
                "count_only": {"type": "boolean",
                               "description": "true = 只返回每文件**命中条数**（路径:条数；默认 false）"},
                "max_results": {"type": "integer",
                                "description": f"结果条数上限（默认 {lim.grep_max_results}；0=不限）"},
                "offset": {"type": "integer",
                           "description": "结果起始序号（0-based；默认 0；满页时用页脚 offset 继续）"},
                "max_file_bytes": {"type": "integer",
                                   "description": "单文件字节上限（默认 10MB；0=不限）"},
            },
            "required": ["path", "pattern"],
        },
        read_only=True,
        path_args=("path",),  # 工作区外路径由安全策略审批
        resource_args={"path": "fs"},
    )
    def file_grep(path: str, pattern: str, include: str = "*",
                  max_results: int | None = None,
                  max_file_bytes: int | None = None,
                  exclude: str = "", before: int | None = None,
                  after: int | None = None,
                  context: int = 0, multiline: bool = False,
                  literal: bool = False, no_ignore: bool = False,
                  case: str = "exact", files_only: bool = False,
                  count_only: bool = False, offset: int = 0) -> str:
        """内容搜索（保真读 + 稳定排序 + 上下文/多行/字面量/排除）。

        设计原理（2026-10-03 能力增强——每一项都为「减少 LLM 往返」）：
        - **上下文行**（before/after/context）：命中即带上下文 ⇒ 省掉"grep 后
          再 file_read 每个文件"的两轮往返（轮次成本 ≫ 多输出的 token 成本）；
        - **多行匹配**（multiline）：结构性文件（HTML/JSON/YAML）一次命中，
          旧实现逐行 search 对 `<div>\\n</div>` 永不命中；
        - **字面量**（literal）：免手工转义失败 ⇒ 免重试；
        - **exclude**：一次搜完多类文件，不必多次 grep；
        - **稳定排序**：结果可复现、模型可稳定引用；
        - 读经保真层（不可解码/二进制 ⇒ **可见计数跳过**，不搜替换字符）。

        Args:
            path: 搜索目录或文件路径
            pattern: 正则（literal=true 时按字面量）
            include: 文件名包含过滤（逗号/花括号多值）
            exclude: 文件名排除（同 include 语法）
            before/after/context: 上下文行数（context 同时设前后；显式优先）
            multiline: 跨行匹配
            literal: 字面量搜索
            max_results: 结果条数上限（默认 200；0=不限）
            max_file_bytes: 单文件字节上限（默认 10MB；0=不限）

        Returns:
            匹配结果（`文件:行号:内容` / 上下文 `文件-行号-内容`；无匹配返回提示）
        """
        result_cap = int(resolve_limit(max_results, lim.grep_max_results))
        file_cap = int(resolve_limit(max_file_bytes, lim.grep_file_max_bytes))
        # 2026-11-13（OUT-000233）：记录级分页——先收集到 offset+cap 再切片；
        # 不额外扫描全树求 total（file_* 不伪造 total）。
        page_offset = max(0, int(offset or 0))
        scan_cap = (result_cap + page_offset) if result_cap else 0
        # 显式 before/after（**含 0**）优先于 context——None 才回落 context
        # （默认值不能写 0：0 是 falsy，会把 `before=0` 误判为"未指定"）
        n_before = max(0, int(before)) if before is not None else max(0, int(context))
        n_after = max(0, int(after)) if after is not None else max(0, int(context))
        # 大小写：**默认对齐 rg（大小写敏感）**——用户 2026-10-03 裁决；智能大小写
        # 需显式 `case="smart"`（pattern 全小写 ⇒ 忽略大小写，含大写 ⇒ 按敏感）。
        # 结果元信息回显**实际生效**状态（精确 / 智能(忽略大小写) / 智能(按敏感)）。
        smart = str(case or "exact").strip().lower() == "smart"
        ignore_case = smart and pattern == pattern.lower()
        # 跨行匹配的 flags 必须在**编译期**给：`Pattern.finditer(s, pos, endpos)`
        # 的第二参是 pos 而非 flags——运行时传 flags 会被当成起点位置（实测永不命中）
        flags = (re.MULTILINE | re.DOTALL) if multiline else 0
        if ignore_case:
            flags |= re.IGNORECASE
        try:
            regex = re.compile(re.escape(pattern) if literal else pattern, flags)
        except re.error as exc:
            # C2：输入校验 = 指引文本（业务语义，非框架失败）
            return f"非法正则表达式: {exc}"
        try:
            full_path = _normalize_path(work_dir, path)
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError(str(exc)) from exc

        def _split_top_level(s: str) -> list[str]:
            """按最外层逗号分隔（跳过花括号组内的逗号——{a,b} 组内逗号
            不拆——2026-08-19 C16 修复：此前直接 split(",") 把 {ts,tsx}
            拆成两个条目导致花括号展开失效）。"""
            parts: list[str] = []
            depth = 0
            cur: list[str] = []
            for ch in s:
                if ch == "{":
                    depth += 1
                elif ch == "}":
                    depth = max(0, depth - 1)
                if ch == "," and depth == 0:
                    parts.append("".join(cur))
                    cur = []
                else:
                    cur.append(ch)
            parts.append("".join(cur))
            return parts

        def _matches(spec: str, name: str) -> bool:
            """include/exclude 匹配（逗号分隔 + {a,b} 真展开）。"""
            patterns: list[str] = []
            for part in _split_top_level(spec):
                patterns.extend(_expand_braces(part.strip()))
            return any(fnmatch.fnmatch(name, p) for p in patterns)

        # 过滤规则：默认遵守 ignore 文件；`no_ignore=true` ⇒ 全放行
        # （用户裁决：用户在 `.gitignore` 里的文件必须**可被要求处理**——否则 harness
        # 永远看不见它们；绕过是**显式动作**，不是隐式放宽）
        rules = IgnoreRules.empty() if no_ignore else ignore_rules
        skipped_files = 0          # 超字节上限（可见计数）
        skipped_unreadable = 0     # 二进制/未知编码（可见计数——不静默跳过）
        records: list[tuple[str, int, int, str, bool]] = []   # (相对路径, 行, 列, 内容, 是否命中)

        def _clip(s: str) -> str:
            """单行展示裁剪（超长行可见标记）。"""
            s = s.rstrip()
            return (s[:lim.grep_line_max_chars] + " …"
                    if len(s) > lim.grep_line_max_chars else s)

        def _search_file(file_path: Path, rel: str) -> None:
            """单文件搜索（保真读；超限/不可解码 ⇒ 计数跳过）。"""
            nonlocal skipped_files, skipped_unreadable
            try:
                if file_cap and file_path.stat().st_size > file_cap:
                    skipped_files += 1
                    return
                tf = read_text(str(file_path), encodings=text_encodings)
            except FidelityError:
                skipped_unreadable += 1
                return
            except OSError:
                return
            text = tf.text.replace("\r\n", "\n")
            if multiline:
                # 跨行匹配：DOTALL 让 `.` 跨行、MULTILINE 让 ^/$ 按行
                for m in regex.finditer(text):
                    line_no = text.count("\n", 0, m.start()) + 1
                    col = m.start() - (text.rfind("\n", 0, m.start()) + 1) + 1
                    snippet = m.group(0)
                    if "\n" in snippet:
                        snippet = " ⏎ ".join(p for p in snippet.split("\n"))
                    records.append((rel, line_no, col, _clip(snippet), True))
                    if scan_cap and len(records) >= scan_cap:
                        return
                return
            lines = text.split("\n")
            hits: list[tuple[int, int]] = []          # (行下标, 列号)
            for i, ln in enumerate(lines):
                m = regex.search(ln)
                if m:
                    hits.append((i, m.start() + 1))
            if not hits:
                return
            if not n_before and not n_after:
                for i, col in hits:
                    records.append((rel, i + 1, col, _clip(lines[i]), True))
                    if scan_cap and len(records) >= scan_cap:
                        return
                return
            for i, col in hits:
                lo, hi = max(0, i - n_before), min(len(lines) - 1, i + n_after)
                for j in range(lo, hi + 1):
                    records.append((rel, j + 1, col if j == i else 0,
                                    _clip(lines[j]), j == i))
                if scan_cap and len(records) >= scan_cap:
                    return

        try:
            # 2026-11-13（OUT-000234 B2）：先构造**稳定排序的候选文件列表**，
            # 再按该顺序扫描——页 = 稳定序列的连续切片（offset 页无重无漏）；
            # 不再对截断后的 records 子集排序（那会破坏页间一致性）。
            candidates: list[tuple[Path, str]] = []
            if os.path.isfile(full_path):
                candidates.append(
                    (Path(full_path), os.path.basename(full_path)))
            else:
                seen_dirs: set[str] = set()
                for root, dirs, files in os.walk(full_path, followlinks=False):
                    # 环防护（2026-10-03）：realpath 去重——junction/symlink 成环会让
                    # 遍历死循环（本仓 `.tmp/参考项目/*` 就是 junction，实测踩过）
                    real_root = os.path.realpath(root)
                    if real_root in seen_dirs:
                        dirs[:] = []
                        continue
                    seen_dirs.add(real_root)
                    # 隐藏目录默认跳过（对齐 rg 默认）；`no_ignore=true` 或用户
                    # 显式 replace 接管过滤时放开
                    hide = skip_hidden and not no_ignore
                    dirs[:] = [d for d in dirs
                               if d not in skip_dirs
                               and not (hide and d.startswith("."))]
                    for name in sorted(files):
                        rel = safe_relpath(os.path.join(root, name), work_dir).replace("\\", "/")
                        if (name in skip_files or rules.is_ignored(rel)
                                or (hide and name.startswith("."))
                                or not _matches(include, name)
                                or (bool(exclude) and _matches(exclude, name))):
                            continue
                        candidates.append((Path(root) / name, rel))
            candidates.sort(key=lambda item: item[1].casefold())
            for file_path, rel in candidates:
                _search_file(file_path, rel)
                if scan_cap and len(records) >= scan_cap:
                    break
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError(f"Error searching {path}: {exc}") from exc
        page = (records[page_offset:page_offset + result_cap]
                if result_cap else records[page_offset:])
        # 收集被 scan_cap 截断 ⇒ 未知是否还有更多：满页给续页提示（不伪造 total）
        more = (len(records) > page_offset + len(page)
                or bool(scan_cap and len(records) >= scan_cap))
        cont = (f"\n... (本页已满——继续：offset={page_offset + len(page)}；"
                f"或提高 max_results/缩小 pattern/include）") if more else ""
        # 结果元信息（2026-10-03 用户要求）：回显**本次实际生效**的搜索状态，
        # 使模型不必猜"过滤/大小写是否生效"——"没搜到"≠"不存在"。
        # 普通结果与汇总视图（files_only/count_only）共用同一口径。
        case_state = ("精确" if not smart
                      else ("智能(忽略大小写)" if ignore_case else "智能(按敏感)"))
        filter_state = _filter_status(no_ignore)
        # 汇总视图（files_only / count_only——**省 token 的形态**：按页聚合）
        if files_only or count_only:
            counts: dict[str, int] = {}
            for rel, _no, _col, _txt, is_hit in page:
                if is_hit:
                    counts[rel] = counts.get(rel, 0) + 1
            lines_out = ([f"{rel}" for rel in counts] if files_only
                         else [f"{rel}:{n}" for rel, n in counts.items()])
            cap_state0 = str(result_cap) if result_cap else "不限"
            hit_state0 = f"{len(page)}" + ("+" if more else "")
            mode = "只列文件" if files_only else "只报计数"
            return (("\n".join(lines_out) if lines_out else "No matches found")
                    + cont
                    + f"\n[搜索 {mode}｜大小写={case_state}"
                      f"｜{filter_state}｜上限={cap_state0}"
                      f"｜命中={hit_state0}｜offset={page_offset}]")
        out_lines: list[str] = []
        prev_rel: str | None = None
        prev_no = 0
        for rel, no, col, content, is_hit in page:
            # 块分隔（rg 风格）：**仅同一文件内**上下文块之间——跨文件由文件名区分，
            # 不必也不能插 `--`（否则每次文件切换都多一行噪声）
            if prev_rel == rel and not is_hit and prev_no and no > prev_no + 1:
                out_lines.append("--")
            out_lines.append(f"{rel}:{no}:{col}:{content}" if is_hit
                             else f"{rel}-{no}-{content}")
            prev_rel, prev_no = rel, no
        notes = ""
        if skipped_files:
            notes += (f"\n... (跳过 {skipped_files} 个超过 {file_cap} 字节的文件"
                      f"——可提高 max_file_bytes 重试)")
        if skipped_unreadable:
            notes += (f"\n... (跳过 {skipped_unreadable} 个不可解码/二进制文件"
                      "——非 UTF-8 文本可在 [tools.file] text_encodings 声明其编码后重搜)")
        cap_state = str(result_cap) if result_cap else "不限"
        hit_state = f"{len(page)}" + ("+" if more else "")
        status_line = (f"\n[搜索 大小写={case_state}｜{filter_state}｜"
                       f"上限={cap_state}｜命中={hit_state}"
                       f"｜offset={page_offset}]")
        if not out_lines:
            return "No matches found" + cont + notes + status_line
        output = "\n".join(out_lines) + cont
        output += notes + status_line
        # 状态行在末尾：head_tail 保留尾部，避免大结果/低预算时反馈被截掉
        return store_preview(output, "grep", dump_dir,
                             lim.result_budget, work_dir,
                             preview_mode="head_tail")

    @registry.register(
        name="glob",
        description=(
            "文件名模式匹配（内置 glob）。支持 **/*.py、src/**/*.ts、*.{ts,tsx} "
            "等模式（{a,b} 花括号展开；不支持逗号分隔多模式——逗号是合法"
            f"文件名字符）；返回匹配文件路径（**稳定排序**），默认上限 {lim.glob_max_results} 条"
            "（max_results；0=不限）。默认遵守工作区 ignore 文件并跳过 "
            ".git/node_modules 等目录；需要连同被忽略的文件一起找时传 no_ignore=true"
            "（同时不跳过隐藏项；skip_dirs 仍由配置决定）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "pattern": {"type": "string", "description": "glob 模式（如 **/*.py、*.{ts,tsx}）"},
                "path": {"type": "string", "description": "搜索目录（默认工作目录）"},
                "max_results": {"type": "integer",
                                "description": f"结果上限（默认 {lim.glob_max_results}；0=不限）"},
                "offset": {"type": "integer",
                           "description": "结果起始序号（0-based；默认 0；满页时用页脚 offset 继续）"},
                "no_ignore": {"type": "boolean",
                              "description": "true = 不读 ignore 文件、不跳过隐藏项"
                                             "（skip_dirs 仍由配置决定）；"
                                             "默认 false = 遵守过滤"},
            },
            "required": ["pattern"],
        },
        read_only=True,
        path_args=("path",),  # 工作区外路径由安全策略审批
        resource_args={"path": "fs"},
    )
    def file_glob(pattern: str, path: str = ".",
                  max_results: int | None = None,
                  no_ignore: bool = False, offset: int = 0) -> str:
        """文件名模式匹配（内置 glob 实现；2026-09-13 默认开放）。

        设计原理：
        - path 默认工作目录；绝对模式（如 C:/x/**/*.py）自动拆分目录+模式
        - 花括号先展开（{a,b}——与 file_grep include/exclude 共用 helper），
          再逐模式拆分/匹配；重叠模式命中同一路径时去重后再排序分页
        - 跳过 .git/node_modules 等目录
        - 结果上限 max_results（默认 500；0=不限）；超预算落盘（全量可回读）

        Args:
            pattern: glob 模式
            path: 搜索目录（默认工作目录）
            max_results: 结果上限（默认 500；0=不限）

        Returns:
            匹配文件路径列表，无匹配返回提示
        """
        result_cap = int(resolve_limit(max_results, lim.glob_max_results))
        # 2026-11-13（OUT-000234 B2）：**收集全部匹配 → 稳定排序 → 再分页**。
        # 此前 scan_cap 截断后再排序，页间无法保证无重无漏；全量收集后
        # total 可如实给出（glob 结果集有界，不用部分结果伪造稳定页）。
        page_offset = max(0, int(offset or 0))
        # T2（PLAN-000427）：先展开花括号，再按**每个展开模式**走原有
        # 绝对/相对拆分 + Path.glob——绝对 brace pattern 因此同样可用；
        # 不引入逗号分隔 pattern（逗号可以是合法文件名）。
        patterns = _expand_braces(pattern)
        try:
            # 绝对模式拆分（对齐 opencode glob split：目录 + 相对模式）
            search_dir = path if path != "." else "."
            # 2026-08-13（复审遗漏 1）：相对 pattern 的 `..` 段可逃逸工作区
            # （如 ../../secret.txt——Python Path.glob 支持 .. 段）——绝对
            # pattern 守卫已堵绝对路径，此处对**每个匹配结果**做 realpath
            # 包含性校验（越界结果拒绝——同类泄露完整闭合）。
            work_real = os.path.realpath(work_dir)
            # 规则集在循环外构造一次（只读判定，循环内复用——不改变过滤语义）。
            rules = IgnoreRules.empty() if no_ignore else ignore_rules
            matches: list[str] = []
            # 重叠 brace（*.{py,py} / {src,src}/**/*.py）会命中同一 realpath：
            # 去重后再排序分页（页间无重、total 不虚高）。
            seen_matches: set[str] = set()
            for expanded in patterns:
                full_dir = _normalize_path(work_dir, search_dir)
                pattern_part = expanded
                if os.path.isabs(pattern_part):
                    # 2026-08-13（第二轮复审【既有·P2】）：拆分到**首个通配符段**
                    # ——此前 Path(pattern).parent 会把 `**` 吸收进目录
                    # （C:\ws\**\*.py → parent=C:\ws\**——不存在的目录——绝对
                    # pattern + ** 组合从不工作）。修正：找首个通配符段。
                    # 2026-08-13（第三小修批次【P3】）：仅 `*`/`?` 触发拆分——
                    # `[` 是 Windows 合法目录名字符（如 data[1]）——按 `[` 拆分
                    # 会被误读为 glob 字符类（dir=data + pattern=[1]\*.py——
                    # 目录查询失效）；字符类目录段本就不支持（原 p.parent 拆分
                    # 同样字面处理）——不引入新能力，只修回归。
                    wildcard_idx = -1
                    for _i, _ch in enumerate(pattern_part):
                        if _ch in "*?":
                            wildcard_idx = _i
                            break
                    if wildcard_idx >= 0:
                        dir_part = pattern_part[:wildcard_idx].rstrip("\\/")
                        pat_part = pattern_part[wildcard_idx:]
                        abs_dir = os.path.realpath(dir_part)
                        if abs_dir != work_real and not abs_dir.startswith(work_real + os.sep):
                            # C2：越界拒绝 = 框架级失败（SANDBOX_BLOCKED 语义）
                            raise ToolError(
                                f"pattern 目录超出工作区（拒绝搜索）: {dir_part}",
                                code=SANDBOX_BLOCKED)
                        full_dir = _normalize_path(work_dir, dir_part)
                        pattern_part = pat_part
                    else:
                        # 无通配符——纯绝对路径（单文件）
                        _p = Path(pattern_part)
                        abs_dir = os.path.realpath(str(_p.parent))
                        if abs_dir != work_real and not abs_dir.startswith(work_real + os.sep):
                            raise ToolError(
                                f"pattern 目录超出工作区（拒绝搜索）: {_p.parent}",
                                code=SANDBOX_BLOCKED)
                        full_dir = _normalize_path(work_dir, str(_p.parent))
                        pattern_part = _p.name
                root = Path(full_dir)
                for p in root.glob(pattern_part):
                    abs_p = os.path.realpath(str(p))
                    if abs_p != work_real and not abs_p.startswith(work_real + os.sep):
                        continue  # 越界（相对逃逸）——拒绝
                    # skip_dirs 只看**工作区相对路径**的段（2026-10-03 修复）：旧实现
                    # 对绝对路径 `p.parts` 判定 ⇒ 工作区**祖先段**名命中 skip_dirs
                    # （如 `.../build/app`）时**全部结果被跳过**——实测 `**/*.py`
                    # 返回 "No files found" 而同目录 `file_grep` 正常（同一语义两处
                    # 实现不一致）。此处同时统一 `rel` 为相对 work_dir（原计算以
                    # 字符串前缀比较，work_dir 非字面前缀时退化）。
                    rel = safe_relpath(abs_p, work_real).replace("\\", "/")
                    # 隐藏文件/目录默认跳过（对齐 rg）；`no_ignore=true` 或用户显式
                    # replace 接管过滤时放开。环防护：glob 结果集受 max_results 上界约束
                    hidden = ((skip_hidden and not no_ignore)
                              and any(part.startswith(".") for part in rel.split("/")))
                    if (p.is_file() and p.name not in skip_files and not rules.is_ignored(rel)
                            and not hidden
                            and not any(part in skip_dirs for part in rel.split("/"))):
                        # D11（2026-10-09）：输出改**相对 work_dir**——本函数上文已算出 `rel`
                        # 且只用于过滤，而输出却用 `str(p)`（绝对路径）⇒ 同函数两个口径；
                        # `file_grep` 一直返回相对路径（`_t1probe/big.txt:5:1:…`）⇒ 两工具口径不一致。
                        # 统一为相对路径：脚本化解析一致，且不把本机路径写进会话/日志。
                        if abs_p not in seen_matches:
                            seen_matches.add(abs_p)
                            matches.append(rel)
        except ToolError:
            raise
        except Exception as exc:
            raise ToolError(f"Error globbing {pattern}: {exc}") from exc
        matches.sort(key=str.casefold)
        total = len(matches)
        page = (matches[page_offset:page_offset + result_cap]
                if result_cap else matches[page_offset:])
        if not page:
            # D12（2026-10-09）：空态文案中文化（与同批工具一致）。
            # DEC-000135：空结果保留“未找到文件”前缀 + 同一过滤状态（含 retry）；
            # offset 超界保留原提示，并附当前过滤状态。
            if matches:
                return (f"未找到文件（offset={page_offset} 超出结果） "
                        f"[{_filter_status(no_ignore)}]")
            return f"未找到文件 [{_filter_status(no_ignore, empty=True)}]"
        more = len(matches) > page_offset + len(page)
        output = "\n".join(page)
        if more:
            output += (f"\n... (本页已满——继续：offset={page_offset + len(page)}；"
                       f"共 {total} 项；或提高 max_results/缩小模式）")
        # DEC-000135：所有非空结果末尾统一一行过滤状态（不再只给空结果提示）。
        output += f"\n[{_filter_status(no_ignore)}]"
        # 状态行在末尾：head_tail 保留尾部，避免大结果/低预算时反馈被截掉
        return store_preview(output, "glob", dump_dir,
                             lim.result_budget, work_dir,
                             preview_mode="head_tail")
