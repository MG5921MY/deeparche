"""
技能管理器与工具族（builtin 独立工具域——2026-08-24 方案 C 定稿）

技能 = **通用工具**——管理器与工具注册一体（recall_tool 模式）——物理在
builtin（依赖仅 core+标准库——不依赖编排与内核——其他 harness 可直接复用）——
bootstrap（orch）零 import 本模块（CLI 创建实例 → 参数注入——同回调模式）。

设计决策（2026-08-24——用户定稿）：
- **无注入**：技能目录不注入（system/user 均不）——技能可见性 = 工具描述
  （tools 参数——每轮请求都带——永不压缩丢失——国内端点 tools 变动零缓存
  影响——实测 12/12）——压缩后无需重注入（无注入概念）
- **主动检索**：模型经 skill_list / skill_search 发现——skill_get 加载
  （tool_result 轮级——kilocode 生产同构）——无 persistent 激活（无生产先例）
- **location 可见**：目录位置在列表/详情返回——模型可 shell 直查技能脚本
- **多词搜索**（2026-08-24）：空白/标点分词——任一命中（OR）——命中词数
  降序（相关性）
- **独立懒刷新**（2026-11-30 P1）：签名 = `SKILL.md` 的 (路径, mtime)；
  `refresh_if_changed` 在 skill_* / `/skills` 读取前与回合边界调用——
  skills 不再属于 tools hot_reload（tools schema 不变）

设计来源：Kilo skill.ts + skill/guidance.ts + tool/skill.ts
"""


import hashlib
import os
import threading
import time
import warnings
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from deeparche.core.command_grammar import CommandResult
from deeparche.core.tools import CommandDef, ToolRegistry
from deeparche.builtin.file_io import (
    FidelityError, normalize_text_encodings, read_text,
)
from deeparche.builtin.limits import ToolLimits
from deeparche.builtin.paging import paginate, render_page

#: 技能扫描深度默认值（`SkillManager.scan_depth` 与产品侧全部消费点共用）。
#: `1` = 只到 `<技能目录>/<名>/SKILL.md`（与 docs/extending.md 的目录约定一致）；
#: `0` = 不限（递归全树）；`N` = 最多 N 层。
#: 2026-10-16 A2⑪：此前 `1` 散在 SkillManager 默认参数与产品侧
#: （`product/orch/app.py` 的 `[skills].scan_depth` 兜底 / 热重载签名的
#: `getattr(..., 1)`）三处 ⇒ 本常量是唯一声明点。
DEFAULT_SCAN_DEPTH = 1


# ============================================================
# Skill 数据结构
# ============================================================

@dataclass
class SkillInfo:
    """Skill 元数据（懒加载：不驻留全文——2026-09-15 万级设计）。"""
    name: str
    description: str = ""
    location: str = ""        # 文件路径（目录可见——shell 直查通道）
    content: str = ""         # 空（懒加载——正文经 load_skill 读取）
    has_frontmatter: bool = False
    mtime: float = 0.0        # 文件 mtime（加载缓存键 + 变更检测）


# ============================================================
# Frontmatter 解析
# ============================================================

def parse_frontmatter(content: str) -> tuple[dict, str]:
    """解析 Markdown frontmatter（单行 `key: value` + **YAML 块标量**）。

    格式：
    ---
    name: my-skill
    description: A useful skill
    ---
    # Skill content...

    2026-10-12 增强：此前只有单行 `key: value`——遇 **YAML 块标量**会把标记本身当值
    （实测 用户技能目录 里 4 个技能的 `description` 被解析成 `|` / `>-` / `>`，
    使 `skill_search` 对它们无法按描述匹配）。现支持最小常用子集：

    - `key: |`（保留换行）/ `key: >`（折叠为空格）；尾部 `-` 去尾换行、`+` 保留；
    - 块 = 紧随的**缩进行**（首个非空行定缩进，缩进更浅即结束）；
    - 不追求完整 YAML（不引依赖）：嵌套 / 列表 / 锚点等仍按单行处理。

    返回：
        (frontmatter_dict, body_content)
    """
    if not content.startswith("---"):
        return {}, content

    end = content.find("---", 3)
    if end == -1:
        return {}, content

    fm_text = content[3:end].strip()
    body = content[end + 3:].strip()

    _block_marks = ("|", ">", "|-", "|+", ">-", ">+")
    fm: dict = {}
    lines = fm_text.splitlines()
    i = 0
    while i < len(lines):
        line = lines[i].strip()
        i += 1
        if ":" not in line:
            continue
        key, value = line.split(":", 1)
        key, value = key.strip(), value.strip()
        if value not in _block_marks:
            fm[key] = value
            continue
        # 块标量：收集缩进块
        block: list = []
        indent = None
        while i < len(lines):
            raw = lines[i]
            if not raw.strip():
                block.append("")
                i += 1
                continue
            cur = len(raw) - len(raw.lstrip())
            if indent is None:
                indent = cur
            if cur < indent:
                break
            block.append(raw[indent:])
            i += 1
        while block and not block[-1].strip():
            block.pop()
        if value.startswith(">"):
            text = " ".join(x.strip() for x in block if x.strip())
        else:
            text = "\n".join(block)
        if not value.endswith("+"):
            text = text.rstrip("\n")
        fm[key] = text
    return fm, body


# ============================================================
# SkillManager — Skill 发现与加载（通用——不依赖编排内部）
# ============================================================

def iter_skill_files(dir_path: str, depth: int = 1) -> list[str]:
    """遍历技能目录下的 `SKILL.md` 路径（**深度单源**——发现与签名共用）。

    B5（2026-10-16）：`SkillManager._scan_directory`（发现）与
    `SkillManager._current_signature`（懒刷新签名）**必须同源**——此前
    签名用 `rglob("SKILL.md")` 全树递归、不读 `scan_depth` ⇒ `scan_depth=1`
    时发现只认第一层、签名却统计全树 ⇒ 改深层文件触发**无意义重载**，
    且签名 docstring 自称"与发现口径一致"（声明失真）。

    深度语义与 `SkillManager.scan_depth` **完全一致**：`1` = 只到
    `<技能目录>/<名>/`；`0` = 不限（递归）；`N` = 最多 N 层。
    **排序保证跨平台发现顺序确定**（与 `_scan_directory` 同一纪律）。
    """
    out: list[str] = []
    for root, dirs, files in os.walk(dir_path):
        rel = os.path.relpath(root, dir_path)
        level = 0 if rel == os.curdir else rel.count(os.sep) + 1
        if depth > 0 and level >= depth:
            dirs[:] = []          # 已达深度上限——不再下钻（本层仍扫）
        else:
            dirs[:] = sorted(d for d in dirs if not d.startswith("."))
        for f in sorted(files):
            if f == "SKILL.md":
                out.append(os.path.join(root, f))
    return out


def iter_resource_files(dir_path: str | Path,
                        cap: int = 0) -> tuple[list[Path], int]:
    """列技能目录的**资源文件**（跳噪声目录 + 收集量有界）。

    F1 + F4（2026-10-16，审计整改）：
    - **F1**：`SKIP_DIRS` 判定改用**相对技能目录**的层级名。此前谓词是
      `any(part in SKIP_DIRS for part in p.parts)`——`p.parts` 是**绝对路径的
      全部祖先段** ⇒ 技能目录的任一祖先名为 `build`/`dist`/`venv`/`.venv`/
      `node_modules`/`__pycache__`/`.git` 时**整份清单被静默清空**（模型看不到
      任何资源文件且无提示）。`builtin/file_tools` 自身口径是"**skip_dirs 只看
      工作区相对段**"——本实现在 `os.walk` 的**每层**比较目录名，语义天然相对。
    - **F4**：此前 `directory.rglob("*")` 有两条开销——① 噪声目录**先下钻
      再过滤**（万级 `node_modules` 白走）；② 上限只在**收集完全部条目后**
      截断 ⇒ 全量 `stat`（"高性能"红线）。现改为**下钻前剪枝**（噪声目录整支
      不进入）+ **无逐条 `is_file()`**（`os.walk` 已分离 files/dirs）+
      **收集量有界**（最多 `cap` 条，`cap<=0` = 不限）。

    **与审计建议的差异（如实记录）**：审计建议"超限**提前停止遍历**"。本实现
    只提前停止**收集**、未提前停止**遍历**——保留"共 N 个资源文件"这一**如实
    陈述**必须全量枚举，而剪枝后遍历已廉价（`os.walk` 只取名字、不做 `stat`）；
    提前停止会让总数要么丢失、要么变成猜测（违反"如实陈述"）。代价是返回顺序
    由"全路径序"变为**目录层级序**（仍然确定、跨平台一致）。

    Args:
        dir_path: 技能基准目录（`SKILL.md` 所在目录）
        cap: 收集上限（0/负数 = 不限）

    Returns:
        `(entries, total)`——`entries` 最多 `cap` 条；`total` = 全量计数。
    """
    from deeparche.builtin.file_tools import SKIP_DIRS
    entries: list[Path] = []
    total = 0
    for root, dirs, files in os.walk(dir_path):
        # 下钻前剪枝（噪声目录整支不进入——F4 的主要开销来源）
        dirs[:] = sorted(d for d in dirs if d not in SKIP_DIRS)
        for name in sorted(files):
            if name == "SKILL.md":
                continue
            total += 1
            if cap <= 0 or len(entries) < cap:
                entries.append(Path(root) / name)
    return entries, total


class SkillManager:
    """Skill 发现与加载（通用工具管理器——无注入职责）。

    设计来源：Kilo SkillV2.Service

    目录显式（平台零约定）：由装配方传入（平台不内置任何约定目录）；
    相对目录按 work_dir 解析；按传入顺序合并，同名后者覆盖前者。

    用法：
        manager = SkillManager(directories=["./skills", "~/my-skills"], work_dir=".")
        manager.discover()           # 扫描发现
        # 工具注册由 builtin/skills.py（展示层回调注入）

    `scan_depth`（2026-10-16——**消除隐含设计**）：扫描深度。
    `1`（默认）= 只到 `<技能目录>/<名>/SKILL.md`（与 `docs/extending.md` 的
    目录约定一致）；`0` = **不限**（递归全树）；`N` = 最多下钻 N 层。
    此前**无深度约束**（`os.walk` 全递归）——合集包（一个技能内含数十个子
    技能，如 `html-anything/next/src/lib/templates/skills/*`）会被**平铺**成
    数十个独立技能，用户"合集算一个"的期望被拒绝。
    **本参数只是数值**——底座不读配置、不认识 `[skills]` 节（平台零约定）。

    `text_encodings`（PLAN-000371）：`[tools.file].text_encodings` 的显式
    注入（builtin 不读 TOML）；发现/加载统一走 `file_io.read_text`，二进制
    或未声明编码的 SKILL.md **跳过并告警**，不以替换字符静默变乱码。
    **本参数只是策略值**——配置解析与校验来源仍是 `builtin/file_io.py`。
    """

    def __init__(
        self,
        directories: list[str],
        work_dir: str = ".",
        *,
        limits: ToolLimits | None = None,
        scan_depth: int = DEFAULT_SCAN_DEPTH,
        text_encodings: tuple[str, ...] = (),
    ) -> None:
        self._work_dir = work_dir
        #: 扫描深度（见类 docstring）：1 = 第一层；0 = 不限；N = 最多 N 层
        self._scan_depth = int(scan_depth)
        self._directories = self._dedupe(directories)
        self._skills: dict[str, SkillInfo] = {}
        # 正文缓存（键 = (name, mtime)——文件变化自动失效；2026-09-15 懒加载）
        self._loaded_content: dict[tuple[str, float], str] = {}
        self._limits = limits or ToolLimits()
        #: 文件文本编码策略（唯一真源 file_io；非法 codec 在构造期 fail-visible）
        self._text_encodings = normalize_text_encodings(text_encodings)
        # 变更可见性（2026-09-15——A5）：按名称聚合表 + 待推送列表
        # （discover 由热重载线程调用——锁保护；pending 由前端回合边界取走）
        self._lock = threading.Lock()
        self._changes: dict[str, dict] = {}   # name -> {action, at, count}
        self._pending: dict[str, dict] = {}   # 未推送（同上形状）
        self._has_baseline = False            # 首扫=基线（不记变更）
        # 懒刷新签名（P1 2026-11-30）：上次 discover 所见 SKILL.md 路径+mtime；
        # None = 尚未发现（首次 refresh 必 discover——建立基线）
        self._last_sig: list[tuple[str, float]] | None = None

    @staticmethod
    def _dedupe(directories: list[str]) -> list[str]:
        """去重（expanduser 归一比较，保持输入顺序）。"""
        seen = set()
        merged = []
        for d in directories:
            expanded = os.path.expanduser(d)
            if expanded not in seen:
                seen.add(expanded)
                merged.append(d)
        return merged

    @property
    def scan_depth(self) -> int:
        """**生效**的扫描深度（只读——单源：发现 / 懒刷新签名 / 展示都读它）。

        F6（2026-10-16）：签名（现 `_current_signature`；此前在
        `product/orch/app.py`）**重新解析** `[skills] scan_depth`，并自带
        `try/except → 1` **静默兜底**；而 `make_skill_manager` 对同一键是
        **可见报错**
        （非法值 `raise ValueError`）⇒ 同一个配置键两种错误策略
        （违反"语义一致"与"配置错误必须可见"）。改为读**生效值**后，
        解析与校验只发生在装配期一处，签名与发现不可能再分叉。

        与 `resolved_directories()` 同一纪律：**暴露生效值，不复制解析逻辑**。
        """
        return self._scan_depth

    def resolved_directories(self) -> list[str]:
        """解析后的扫描目录（expanduser；相对目录按 work_dir 解析）。

        供热重载/展示层读取实际扫描位置（单源——不复制解析逻辑）。
        """
        resolved = []
        for d in self._directories:
            expanded = os.path.expanduser(d)
            if not os.path.isabs(expanded):
                expanded = os.path.join(self._work_dir, expanded)
            resolved.append(expanded)
        return resolved

    def add_directory(self, directory: str) -> bool:
        """追加扫描目录（2026-09-16 R5——公共 API：产品侧此前直改
        `_directories` 私有属性）。已存在（expanduser 归一比较）→ False。

        Args:
            directory: 目录（支持 ~；相对路径按 work_dir 解析）

        Returns:
            是否实际追加
        """
        if os.path.expanduser(directory) in {
                os.path.expanduser(d) for d in self._directories}:
            return False
        self._directories.append(directory)
        return True

    def remove_directories(self, directories: list[str]) -> int:
        """移除扫描目录（2026-09-16 R5——公共 API）。

        Args:
            directories: 待移除目录（expanduser 归一比较）

        Returns:
            实际移除数量
        """
        drop = {os.path.expanduser(d) for d in directories}
        before = len(self._directories)
        self._directories = [
            d for d in self._directories
            if os.path.expanduser(d) not in drop]
        return before - len(self._directories)

    def _current_signature(self) -> list[tuple[str, float]]:
        """技能目录轻量签名 = 每个 `SKILL.md` 的 (路径, mtime)。

        与发现**同源**（`iter_skill_files` + `scan_depth`）：签名不覆盖
        发现不扫描的层/文件，避免"签名变了但发现结果没变"的无意义刷新
        （B5 深度单源纪律）。
        """
        sig: list[tuple[str, float]] = []
        for expanded in self.resolved_directories():
            if not os.path.isdir(expanded):
                continue
            for fpath in iter_skill_files(expanded, self._scan_depth):
                try:
                    sig.append((fpath, os.stat(fpath).st_mtime))
                except OSError:
                    pass
        return sig

    def refresh_if_changed(self) -> bool:
        """签名变化才重新发现（skills **独立懒刷新**——不依赖 tools hot_reload）。

        签名 = `SKILL.md` 的 (路径, mtime)（`_current_signature`——与发现同一
        实现）。无变化 ⇒ 仅一次目录遍历；有变化 ⇒ `discover()`（原子替换 +
        变更记录 + 待推送——通知仍由回合边界单一出口消费）。

        Returns:
            是否发生了重新发现。
        """
        if self._current_signature() == self._last_sig:
            return False
        self.discover()
        return True

    def discover(self) -> list[SkillInfo]:
        """扫描目录以发现 Skills（2026-09-15：diff 记录变更 + 原子交换）。

        变更可见性（A5）：与上次发现结果对比（新增/移除/描述变更），写入
        聚合变更表 + 待推送列表（只记"变了什么"——具体清单经 list/search
        查询，不进工具描述）。

        P1（2026-11-30）：同时刷新懒刷新签名基线——发现即"已见当前磁盘状态"
        ⇒ 紧随其后的 `refresh_if_changed` 不会重复扫描替换。
        """
        # 签名先于扫描取值：若两者之间文件又变了，下次 refresh 会再触发
        # （旧签名 vs 新磁盘 ⇒ 多一次发现，不会漏变更）。
        _sig = self._current_signature()
        found: dict[str, SkillInfo] = {}
        for expanded in self.resolved_directories():
            if not os.path.isdir(expanded):
                continue
            self._scan_directory(expanded, found, self._scan_depth)
        with self._lock:
            # 首次发现 = 基线（不记变更——否则启动即"全部新增"泛滥；
            # 跨会话变更由 apply_snapshot(上次快照) 权威对比，见 A5）
            _had_baseline = self._has_baseline
            old = self._skills if _had_baseline else {}
            self._skills = found
            self._has_baseline = True
            if _had_baseline:
                for name in found:
                    prev = old.get(name)
                    if prev is None:
                        self._record_change(name, "added")
                    elif prev.description != found[name].description:
                        self._record_change(name, "updated")
                for name in old:
                    if name not in found:
                        self._record_change(name, "removed")
            # 正文缓存随技能变化自然失效（键含 mtime）；防无界增长
            if len(self._loaded_content) > max(256, len(found) * 2):
                self._loaded_content.clear()
            self._last_sig = _sig
        return list(found.values())

    # ---- 变更可见性（A5——2026-09-15） ----

    def _record_change(self, name: str, action: str) -> None:
        """记录变更（调用方持锁）：按名称聚合 + 上限（0=不限）。"""
        entry = {"name": name, "action": action, "at": time.time(),
                 "count": 1}
        prev = self._changes.pop(name, None)
        if prev is not None:
            entry["count"] = prev.get("count", 1) + 1
            entry["at"] = time.time()
        self._changes[name] = entry          # 移到尾部 = 最近
        p = self._pending.pop(name, None)
        if p is not None:
            entry_p = dict(entry)
            entry_p["count"] = p.get("count", 1) + 1
            self._pending[name] = entry_p
        else:
            self._pending[name] = dict(entry)
        cap = int(getattr(self._limits, "change_log_max", 0) or 0)
        if cap > 0:
            while len(self._changes) > cap:
                self._changes.pop(next(iter(self._changes)))
            while len(self._pending) > cap:
                self._pending.pop(next(iter(self._pending)))

    def changes(self, *, limit: int = 0, offset: int = 0) -> list[dict]:
        """聚合变更表（最近优先）。0 = 不限（分页由调用方渲染）。"""
        with self._lock:
            entries = list(self._changes.values())[::-1]
        page, _total, _off = paginate(entries, top=limit, offset=offset)
        return page

    def changes_total(self) -> int:
        with self._lock:
            return len(self._changes)

    def take_pending(self) -> list[dict]:
        """取走待推送变更（前端回合边界调用——取后清空）。"""
        with self._lock:
            entries = list(self._pending.values())
            self._pending = {}
        return entries

    def snapshot(self) -> dict:
        """能力快照（跨会话对比——name → 描述哈希；不存内容）。"""
        with self._lock:
            return {name: _desc_hash(s.description)
                    for name, s in self._skills.items()}

    def apply_snapshot(self, prev: dict | None) -> list[dict]:
        """与上次快照对比（启动时调用）→ 记录变更，返回变更条目。

        解决"重启后模型不知道变了"（A5 快照对比）：上次快照 vs 当前
        技能表（新增/移除/描述哈希变化）。
        """
        prev = dict(prev or {})
        with self._lock:
            cur = {name: _desc_hash(s.description)
                   for name, s in self._skills.items()}
            entries = []
            for name in cur:
                if name not in prev:
                    self._record_change(name, "added")
                    entries.append(dict(self._changes[name]))
                elif prev[name] != cur[name]:
                    self._record_change(name, "updated")
                    entries.append(dict(self._changes[name]))
            for name in prev:
                if name not in cur:
                    self._record_change(name, "removed")
                    entries.append(dict(self._changes[name]))
            return entries

    def list_skills(self) -> list[SkillInfo]:
        """列出所有已发现的 Skills。"""
        return list(self._skills.values())

    def search(self, query: str) -> list[SkillInfo]:
        """关键词检索（2026-08-24 多词支持——分词 OR 语义 + 相关性排序）。

        背景：模型常一次输入多个词（"image 图片 视觉 多模态"——同义/近义
        描述）——整串包含匹配必然失败（无技能描述含整串）→ 多次搜索。
        修正：按空白/标点分词——**任一命中**（OR）——按命中词数降序
        （多词命中的技能更相关——排前）。

        Args:
            query: 检索词（空格/标点分隔多个关键词）

        Returns:
            匹配技能（相关性降序）
        """
        import re as _re
        q = (query or "").strip().lower()
        if not q:
            return self.list_skills()
        terms = [t for t in _re.split(r"[\s,，、;；/]+", q) if t]
        if not terms:
            return self.list_skills()

        def _scores(s: SkillInfo) -> tuple[int, int]:
            """(名称命中词数, 描述命中词数)——名称命中权重更高（2026-09-15）。"""
            name = s.name.lower()
            desc = (s.description or "").lower()
            n_hit = sum(1 for t in terms if t in name)
            d_hit = sum(1 for t in terms if t in desc)
            return n_hit, d_hit

        scored = [(s, _scores(s)) for s in self._skills.values()]
        hits = [(s, n, d) for s, (n, d) in scored if (n + d) > 0]
        # 相关性降序：名称命中优先，再描述命中，最后名称（稳定可复现）
        hits.sort(key=lambda x: (-x[1], -x[2], x[0].name))
        return [s for s, _, _ in hits]

    def count(self) -> int:
        """已发现技能数量。"""
        return len(self._skills)

    def load_skill(self, name: str) -> str:
        """加载 Skill 内容（正文 + 基准目录说明 + 文件清单）。

        2026-08-16（路径告知——kilo 概念提取）：正文引用 scripts/ 等
        相对路径时模型不知绝对路径（shell 执行必然失败）——末尾追加
        基准目录说明与文件清单（≤10 个——目录内非 SKILL.md 文件）——
        模型可直接定位资源（含 shell 直查通道）。
        """
        skill = self._skills.get(name)
        # 缓存键含 mtime——文件变化自动失效（2026-09-15 懒加载）
        cache_key = (name, skill.mtime) if skill is not None else None
        if cache_key is not None and cache_key in self._loaded_content:
            return self._loaded_content[cache_key]

        if not skill:
            # 2026-08-24（P1——错误可感知）：未找到附可用技能提示——
            # 模型可自纠正（避免停住——直接给出候选）
            avail = ", ".join(sorted(self._skills.keys())) or "(无技能)"
            # C2：miss = 指引文本（业务语义——附候选清单可自纠）
            return f"skill '{name}' not found。可用技能: {avail}"

        try:
            # 编码真源 = file_io（二进制/未声明编码 ⇒ 可见 ToolError，不 replace）
            content = read_text(
                skill.location, encodings=self._text_encodings).text
            _, body = parse_frontmatter(content)
            # 基准目录说明（SKILL.md 型技能才有目录级资源——普通 .md 技能无）
            location_path = Path(skill.location)
            directory = location_path.parent
            base_note = ""
            files_note = ""
            if location_path.name == "SKILL.md":
                base_note = (
                    f"\n\nBase directory for this skill: {directory}\n"
                    "Relative paths in this skill (e.g., scripts/, reference/) "
                    "are relative to this base directory."
                )
                try:
                    # 递归列目录内资源文件（子目录脚本也必须可见——绝对路径）
                    # A3/F1/F4（2026-10-16）：遍历**单源** `iter_resource_files`
                    # ——噪声目录**下钻前剪枝**（`SKIP_DIRS` 单源 = file_tools）
                    # + 收集量有界 + 判定用**相对层级名**（见该函数 docstring）。
                    # **不按 `scan_depth` 限深**：资源清单需要看到深层文件
                    # （如 `scripts/sub/x.py`），限深会漏真实资源。
                    cap = self._limits.skill_file_list_max or 0
                    entries, total = iter_resource_files(directory, cap)
                    if entries:
                        files_note = "\n\n<skill_files>\n" + "\n".join(
                            f"<file>{p}</file>" for p in entries) + \
                            "\n</skill_files>"
                        if total > len(entries):
                            files_note += (
                                f"\n（共 {total} 个资源文件——"
                                f"已列出 {len(entries)}；其余可用 shell 列出目录）")
                except OSError:
                    pass  # 目录不可读——无文件清单（正文仍返回）
            result = body + base_note + files_note
            if cache_key is not None:
                self._loaded_content[cache_key] = result
            return result
        except Exception as exc:
            # C2：加载失败经哨兵结构化（文案保持原状）
            from deeparche.core.errors import ToolError
            raise ToolError(f"Error loading skill '{name}': {exc}") from exc

    # 2026-09-15（A4 热重载简化）：refresh_tools 已删除——工具描述为稳定
    # 契约（不含数据），技能变化只需 discover()（工具 fn 调用时读最新）。

    # ---- 内部方法 ----

    def _scan_directory(self, dir_path: str, found: dict[str, "SkillInfo"],
                        depth: int = 1) -> None:
        """扫描单个目录（2026-09-11：排序枚举——发现顺序跨平台确定）。

        背景：NTFS 与 ext4 的目录枚举顺序不同，此前未排序导致技能发现
        顺序平台相关（检索同分时的稳定排序结果随之漂移——WSL 实测
        test_skills_resume 同分项 alpha/beta 顺序翻转）。

        2026-09-15（口径收紧——对齐 docs/extending.md 约定）：**只认
        `SKILL.md`**（技能 = `<技能目录>/<skill-name>/SKILL.md`）。此前
        递归注册目录内**所有 .md**——大型技能库把 README/LEARNINGS/
        references 等文档也注册成"技能"（实测 272 个中 149 个是文档），
        虚高数量并污染 skill_search/skill_list；非 SKILL.md 文件仍作为
        **资源**经 skill_get 的资源清单可见（不丢失）。

        2026-10-16（**深度显式**）：新增 `depth` 约束——`1` = 只到
        `<技能目录>/<名>/`；`0` = 不限（递归）；`N` = 最多 N 层。
        **当前层仍扫**（只停止继续下钻），故 `depth=1` 会注册第一层的
        `SKILL.md`、但不进入其子目录。
        """
        # B5：遍历**单源**（`iter_skill_files`——与热重载签名同一实现）
        for fpath in iter_skill_files(dir_path, depth):
            self._try_load_skill(fpath, dir_path, found)

    def _try_load_skill(self, fpath: str, base_dir: str,
                        found: dict[str, "SkillInfo"]) -> None:
        """尝试从文件加载 Skill（懒加载：discover 只保留 frontmatter 元数据）。

        读取/解码统一走 `file_io.read_text`（编码真源）：二进制或未声明编码的
        SKILL.md **跳过并告警**（不静默替换成 U+FFFD 乱码）；正文仍不驻留，
        只在 skill_get 时按需读取。
        """
        try:
            content = read_text(
                fpath, encodings=self._text_encodings).text
            mtime = os.path.getmtime(fpath)
        except FidelityError as exc:
            warnings.warn(f"[技能] 跳过不可解码/二进制技能文件 {fpath}: {exc}",
                          RuntimeWarning)
            return
        except OSError:
            return

        fm, _body = parse_frontmatter(content)

        # 确定 skill 名称
        name = fm.get("name", "")
        if not name:
            # 从文件名推断
            from deeparche.builtin.file_tools import safe_relpath  # 跨盘安全（2026-10-12）
            rel = safe_relpath(fpath, base_dir)
            name = Path(rel).stem
            if name == "SKILL":
                name = Path(rel).parent.name

        # 后加载覆盖先加载（对齐文档"加载顺序按优先级合并，同名后者覆盖前者"）
        if not name:
            return

        # 描述可见性兜底（2026-10-12）：空描述 ⇒ `skill_search` 无法按描述匹配
        # （静默退化）——点名告警便于定位（与"配置错误必须可见"同纪律）
        desc = str(fm.get("description", "") or "").strip()
        if not desc:
            warnings.warn(f"[技能] {fpath} 缺少可解析的 description"
                          f"（skill_search 将无法按描述匹配它）", RuntimeWarning)

        found[name] = SkillInfo(
            name=name,
            description=desc,
            location=fpath,
            content="",           # 懒加载：正文不驻留（skill_get 读取）
            has_frontmatter=bool(fm),
            mtime=mtime,
        )



def _desc_hash(desc: str) -> str:
    """描述哈希（能力快照用——不存内容）。"""
    return hashlib.sha1((desc or "").encode("utf-8")).hexdigest()[:12]


def _page_size(manager: Any) -> int:
    """默认页大小（0=不限——P0 默认开放；用户可配）。"""
    return int(getattr(getattr(manager, "_limits", None),
                       "skill_name_list_max", 0) or 0)


def _budget(manager: Any) -> int:
    """结果预算（页脚保底用；0=不限）。"""
    return int(getattr(getattr(manager, "_limits", None),
                       "result_budget", 0) or 0)


def _refresh_if_changed(manager: Any) -> None:
    """读取技能库前做一次轻量签名检查（有变化才 discover）。

    duck-typing：没有 `refresh_if_changed` 的替身（测试/旧对象）保持原行为
    ——刷新是**读路径**的增强，不是读路径的必需依赖。
    """
    refresh = getattr(manager, "refresh_if_changed", None)
    if callable(refresh):
        refresh()


def _load_skill(manager: Any, name: str) -> str:
    """`skill_get` / `/skills show` 单源：先刷新再加载。"""
    _refresh_if_changed(manager)
    return manager.load_skill(name)


def _render_count(manager: Any) -> str:
    """`skill_count` 单源：先刷新再计数。"""
    _refresh_if_changed(manager)
    return f"已注册技能数量: {manager.count()}"


def _render_skill_list(manager: Any, top: int | None,
                       offset: int = 0) -> str:
    """渲染技能列表（分页：计数头 + 续查页脚——默认页大小 0=不限）。"""
    _refresh_if_changed(manager)
    skills = sorted(manager.list_skills(), key=lambda x: x.name)
    if top is None:
        top = _page_size(manager)
    page, total, off = paginate(skills, top=int(top or 0),
                                offset=int(offset or 0))
    items = [f"- {s.name}: {s.description or '(无描述)'} "
             f"(location: {s.location})" for s in page]
    return render_page(
        items, total=total, offset=off, unit="个", budget=_budget(manager),
        continue_hint=f"skill_list(offset={{offset}}, top={int(top or 0)})",
        empty_text=("没有发现已注册的技能（可在 deeparche.toml "
                    "[skills].directories 配置目录）。"))


def _render_search(manager: Any, query: str, top: int | None = None,
                   offset: int = 0) -> str:
    """渲染检索结果（分页：命中计数 + 续查页脚）。"""
    _refresh_if_changed(manager)
    hits = manager.search(query)
    if not hits:
        return (f"没有找到与 '{query}' 匹配的技能。"
                f"可先用 skill_list 查看全部技能。")
    if top is None:
        top = _page_size(manager)
    page, total, off = paginate(hits, top=int(top or 0),
                                offset=int(offset or 0))
    items = [f"- {s.name}: {s.description or '(无描述)'} "
             f"(location: {s.location})" for s in page]
    return render_page(
        items, total=total, offset=off, unit="个", budget=_budget(manager),
        continue_hint=(f"skill_search(query={query!r}, "
                       f"offset={{offset}}, top={int(top or 0)})"))


def _render_changes(manager: Any, limit: int | None = None,
                    offset: int = 0) -> str:
    """渲染技能变更记录（聚合表——最近优先；分页）。"""
    _refresh_if_changed(manager)
    total = manager.changes_total()
    if total == 0:
        return "（暂无技能变更记录——本次会话内技能目录未发生过增删改）"
    if limit is None:
        limit = int(getattr(getattr(manager, "_limits", None),
                            "change_log_max", 0) or 0)
    entries = manager.changes(limit=int(limit or 0), offset=int(offset or 0))
    items = []
    for e in entries:
        ts = time.strftime("%H:%M:%S", time.localtime(e.get("at") or 0))
        suffix = f" ×{e['count']}" if int(e.get("count") or 1) > 1 else ""
        items.append(f"- [{ts}] {e.get('action')}: {e.get('name')}{suffix}")
    return render_page(
        items, total=total, offset=max(0, int(offset or 0)), unit="条",
        budget=_budget(manager),
        continue_hint=f"skill_changes(offset={{offset}}, limit={int(limit or 0)})")


def register_skill_tools(registry: ToolRegistry, manager: Any) -> None:
    """注册 skill 工具族（list/search/get/count/changes——builtin 薄封装）。

    2026-09-15（引导归位 + 描述去数据化——用户定稿）：
    - 描述 = **稳定契约**（用途/何时用/出口）——**不含数量、不含名册**
      （动态数据经调用返回；技能增删改不再改动工具描述——零 churn，
      对"tools 参与缓存"的端点也安全）；
    - 分页（`top`/`offset` + 计数头 + 续查页脚）——默认页大小
      `skill_name_list_max`（0=不限）；大库分批查看（防"一次查不完→
      反复走死路"）；
    - 变更可见性（A5）：`skill_changes` 查最近增删改；发生即通知走前端
      drain（尾部注入——缓存安全）。

    Args:
        registry: 目标工具注册表
        manager: SkillManager 实例（装配注入——duck-typing——不 import orch）
    """
    registry.add(
        name="skill_list",
        description=(
            "列出已注册技能（名称/描述/位置）——任务涉及专用流程时先查看。"
            "技能多时用 top/offset 分批（结果含总数与续查参数），"
            "或改用 skill_search 按关键词缩小范围；无匹配按通用流程继续。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "top": {
                    "type": "integer",
                    "description": ("本页条数（缺省=配置页大小；"
                                    "0=全部一页）"),
                },
                "offset": {
                    "type": "integer",
                    "description": "起始序号（缺省 0——续查用页脚给出的值）",
                },
            },
        },
        fn=lambda top=None, offset=0: _render_skill_list(manager, top, offset),
        scope="builtin",
    )
    registry.add(
        name="skill_search",
        description=(
            "按关键词检索技能（名称命中优先，其次描述；多词空格分隔——"
            "任一命中即返回）。技能多时优先用本工具（结果含命中总数与"
            "续查参数，可 top/offset 分批）。先输 1-2 个精炼关键词，"
            "结果不足时再换词；无匹配按通用流程继续。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "query": {
                    "type": "string",
                    "description": "检索关键词（空格/标点分隔多个——任一命中）",
                },
                "top": {
                    "type": "integer",
                    "description": "本页条数（缺省=配置页大小；0=全部一页）",
                },
                "offset": {
                    "type": "integer",
                    "description": "起始序号（缺省 0——续查用页脚给出的值）",
                },
            },
            "required": ["query"],
        },
        fn=lambda query, top=None, offset=0: _render_search(
            manager, query, top, offset),
        scope="builtin",
    )
    registry.add(
        name="skill_get",
        description=(
            "加载指定技能的完整内容（含基准目录说明与资源文件清单）。"
            "加载后**按技能中的流程执行**（需要其脚本时用清单里的绝对路径）。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "name": {
                    "type": "string",
                    "description": "技能名（见 skill_list / skill_search）",
                },
            },
            "required": ["name"],
        },
        fn=lambda name: _load_skill(manager, name),
        scope="builtin",
    )
    registry.add(
        name="skill_count",
        description="查看已注册技能数量（数量不进工具描述——经调用返回）。",
        parameters={"type": "object", "properties": {}},
        fn=lambda: _render_count(manager),
        scope="builtin",
    )
    registry.add(
        name="skill_changes",
        description=(
            "查看技能库最近的增删改记录（按名称聚合——最近优先）。"
            "收到「技能库已更新」提示或不确定某技能是否可用时查看。"
        ),
        parameters={
            "type": "object",
            "properties": {
                "limit": {
                    "type": "integer",
                    "description": "本页条数（缺省=配置上限；0=全部一页）",
                },
                "offset": {
                    "type": "integer",
                    "description": "起始序号（缺省 0——续查用页脚给出的值）",
                },
            },
        },
        fn=lambda limit=None, offset=0: _render_changes(
            manager, limit, offset),
        scope="builtin",
    )
    # /skills 命令（2026-08-25 分离注册重建；2026-10-17 子菜单补齐）：用户
    # 入口——**薄封装既有实现**（路径单一）：五个子命令各自调用工具族同一
    # 函数（`list`→`_render_skill_list` / `search`→`_render_search` /
    # `changes`→`_render_changes` / `count`→`_render_count` /
    # `get`→`_load_skill`）——**不新写渲染逻辑**（同一概念两套定义
    # 必然漂移——本仓库已多次付出该代价）。
    #
    # **可见性语义（2026-10-17 明确——改动不得越界）**：
    # - `ctx.emit` 只写 stdout（`CommandContext.emit` 落 CLI 输出栈）——
    #   **不进 `messages`** ⇒ 用户敲了什么，模型完全不知道；
    # - 技能对模型的可见性**仍然**是「工具描述 + `skill_get` 工具」（模块
    #   docstring 的"无注入"）；
    # - 故本命令**不设 `ctx.request_run`、不调 `context.inject`**：`get` 只是
    #   把 `load_skill` 的返回文本**打印给用户自己看**（终端自查），不注入、
    #   不让模型感知——模型要正文仍得自己调 `skill_get`（两条通道互不越权）。
    _SKILLS_USAGE = "list | search <关键词> | count | changes | show <名称>"

    def _emit_text(ctx: Any, text: str) -> None:
        """多行文本逐行 emit（缩进两格——与 `/mcp` `_cmd_mcp` 同形）。"""
        for line in text.splitlines():
            ctx.emit(f"  {line}", "info")

    def _cmd_skills(ctx: Any, arg: str) -> CommandResult:
        """/skills [list | search <关键词> | count | changes | get <名称>]。

        无参 = 等同 `list`（**逐字保持** 2026-08-25 起的既有行为——输出
        文本与缩进不变）。未知子命令**可见报错并列出可用子命令**（不静默
        回退到 list——静默回退会让打错的用户以为命令已生效）。
        """
        raw = (arg or "").strip()
        if not raw:
            _emit_text(ctx, _render_skill_list(manager, None))
            return CommandResult.ok_result()
        action, _, rest = raw.partition(" ")
        action = action.lower()
        rest = rest.strip()
        if action == "list":
            _emit_text(ctx, _render_skill_list(manager, None))
            return CommandResult.ok_result()
        if action == "search":
            if not rest:
                ctx.emit("用法：/skills search <关键词>"
                         "（多词空格分隔——名称命中优先，其次描述）", "err")
                return CommandResult.user_error("missing_value", "")
            # 用户输入边界：补全菜单的候选标签写作 `search "<关键词>"`——照抄
            # 会带引号，而引号会参与匹配（必然搜不到）。剥掉一层成对引号。
            query = rest
            if len(query) >= 2 and query[0] == query[-1] and query[0] in "\"'":
                query = query[1:-1].strip()
            _emit_text(ctx, _render_search(manager, query))
            return CommandResult.ok_result()
        if action == "count":
            _refresh_if_changed(manager)
            ctx.emit(f"已注册技能：{manager.count()} 个", "info")
            return CommandResult.ok_result()
        if action == "changes":
            _emit_text(ctx, _render_changes(manager))
            return CommandResult.ok_result()
        if action == "show":
            if not rest:
                ctx.emit("用法：/skills show <名称>（名称用 `/skills list` 查看）",
                         "err")
                return CommandResult.user_error("missing_value", "")
            # 补全候选/手输都可能带成对引号；show 名称先剥一层。
            name = rest.strip()
            if len(name) >= 2 and name[0] == name[-1] and name[0] in "\"'":
                name = name[1:-1]
            # 技能不存在**不抛**：`load_skill` 返回指引文本（含可用技能清单）
            # ——直接打印即"可见且可自纠"。
            _emit_text(ctx, _load_skill(manager, name))
            return CommandResult.ok_result()
        ctx.emit(f"未知子命令 {action!r}——用法：/skills [{_SKILLS_USAGE}]", "err")
        return CommandResult.user_error("unknown_subcommand", "")

    from deeparche.core.command_grammar import A, G
    registry.add_command(CommandDef(
        "/skills",
        # help 必须**逐字**含 `skills_args` 的五个候选值（list/search/count/
        # changes/get）——守卫 `scripts/check_command_completion.py` 第 3 类
        # 判据「help 缺字面 = 用户看不到这个子命令」按字面在 help 里查找。
        "查看技能（list 列表 / search 检索 / count 数量 / changes 变更 / show 详情）",
        _cmd_skills,
        grammar=G(subs={
            "list": G(), "search": G(positionals=(A(
                "none", name="query", free_text=True, required=True),)),
            "count": G(), "changes": G(),
            "show": G(positionals=(A("skill_names", name="name",
                                      required=True),)),
        }, label_source="skills_args"),
    ))
