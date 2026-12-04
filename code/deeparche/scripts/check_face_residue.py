#!/usr/bin/env python3
"""归档面零残留守卫（2026-10-01）——展示层归档后，树内不得再有**活引用**。

背景（用户 2026-10-01 口径）：展示层要**可加载/可卸载**；`webui` 归档、`dsh`
路线冻结归档后**封存** ⇒ 必须"**快速移除且零残留**"，且后续可按当时 API **快速恢复**。
本守卫把"零残留"变成机械判据——不靠人肉 grep、不靠记忆。

判据（逐条可实测；任一条命中即红）
  R1 模块路径     `deeparche.product.<face>`（可 import 的模块路径）
                  `<face>` 的路径形态 `product/<face>` 与 `product.<face>`
  R2 专属运行时文件 `<face>` 自己的运行态/构建产物名（如 `webui.json`）
  R3 专属守卫/脚本  随 face 归档的守卫与盘点脚本名
  R4 专属打包面     仅服务该 face 的 extras / 打包描述文件 / 可选依赖名

"归档面是否在档"由**目录存在性**判定：`code/deeparche/product/<face>` 存在 ⇒
该 face **未归档** ⇒ 自动放行（**恢复演练/恢复后本守卫自动转绿——不需要改守卫代码**）。

扫描范围：仓库 `code/` + `docs/` + 根级文本文件。
**排除**（每次运行**显式打印**——不做隐形豁免）：
  - `code/archived/**`  归档面自身（恢复所需的原始字节 + RESTORE.md）
  - `.tasks/**`         项目记忆（历史方案/执行记录本就叙述归档面）
  - `.tmp*/**` `archive/**` `.git/**` `node_modules/**` `__pycache__/`
  - 二进制 / >512 KB 大文件（静态资源与生成物）
  - 判据字符串的**来源文件**（本守卫 + 其红/绿测试——逐个具名于 SELF_REFERENTIAL：
    测试必须包含反面样本，否则无法证明守卫会红）

白名单（**具名 + 必须附理由**——缺理由视为违规，防止白名单变成垃圾桶）：
  - `code/deeparche/CHANGELOG.md` —— 历史发行记录（append-only；改写=伪造历史）

退出码：0 = 通过；1 = 存在残留（逐条打印 + 修复提示 + 归档/恢复指路）。
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

# ── 归档面声明（**单一来源**：新增归档面只加一条）───────────────────────────
# patterns 用**正则源形式**书写：`\.` `[/.]` 等既表达判据，也避免本守卫
# 自身源码被自己的字面量命中（判据的可读性优先于技巧）。
FACES: dict[str, dict] = {
    "webui": {
        "live_dir": "code/deeparche/product/webui",
        "archive_dir": "code/archived/webui",
        "patterns": (
            re.compile(r"deeparche\.product\.webui"),
            re.compile(r"product[/.]webui"),
            re.compile(r"webui\.json"),
            re.compile(r"check_webui_wiring"),
            re.compile(r"webui_pane_recon"),
        ),
    },
    "desktop": {
        "live_dir": "code/deeparche/product/desktop",
        "archive_dir": "code/archived/desktop",
        "patterns": (
            re.compile(r"deeparche\.product\.desktop"),
            re.compile(r"product[/.]desktop"),
            re.compile(r"deeparche-desktop\.spec"),
            re.compile(r"pywebview"),
        ),
    },
    "dsh": {
        "live_dir": "code/deeparche/product/dsh",
        "archive_dir": "code/archived/dsh",
        "patterns": (
            re.compile(r"deeparche\.product\.dsh"),
            re.compile(r"product[/.]dsh"),
            re.compile(r"test_dsh_bridge"),
            re.compile(r"dsh_engine"),
            re.compile(r"dsh_plugin"),
            re.compile(r"dsh-deeparche-engine"),
        ),
    },
}

# 扫描根（相对仓库根）
SCAN_ROOTS = ("code", "docs")
# 根级单文件（相对仓库根）
# T8b 2026-10-06：两份示例 toml 已从仓库根迁入 `code/deeparche/examples/config/`
# ⇒ 由 SCAN_ROOTS 的 `code` 根**自然覆盖**，从本表摘除（不是放弃扫描）。
SCAN_FILES = ("pyproject.toml", "README.md", "AGENTS.md",
              "requirements.txt", "uv.lock")
# 目录排除（任一层名命中即跳过）
EXCLUDE_DIRS = {"archived", ".tasks", ".tmp", ".tmp-simple", "archive", ".git",
                "node_modules", "__pycache__", ".venv", "dist", "build",
                ".pytest_cache", ".ruff_cache", ".idea", ".kilo", ".kiro",
                ".mimocode", ".playwright-mcp", ".deeparche"}
# 具名白名单：路径前缀 → 理由（**空理由 = 违规**——见模块 docstring）
WHITELIST: tuple[tuple[str, str], ...] = (
    ("code/deeparche/CHANGELOG.md",
     "历史发行记录（append-only）——改写历史等于伪造记录"),
    # 知识库历史证据层：只描述归档面历史，不是 active import/构建引用。
    # 只放行以下逐条历史路径；当前架构/方法/覆盖规则仍必须保持零残留。
    ("docs/private/knowledge/90-ARCHIVE/",
     "历史档案；只描述归档面历史，不是 active import/构建引用"),
    ("docs/private/knowledge/30-DECISIONS/3001-task-era-decisions.md",
     "任务期决策快照；只描述归档面历史，不是 active import/构建引用"),
    ("docs/private/knowledge/95-DIVERGENCES.md",
     "分叉记录；只描述归档面历史，不是 active import/构建引用"),
)
# 判据字符串的**来源文件**（守卫自身 + 其红/绿测试）——测试**必须**包含反面样本，
# 否则无法证明守卫会红。逐个具名，不做通配。
SELF_REFERENTIAL: tuple[str, ...] = (
    "code/deeparche/scripts/check_face_residue.py",
    "code/deeparche/tests/test_face_residue_guard.py",
)
MAX_BYTES = 512 * 1024


def _repo_root() -> Path | None:
    """仓库根解析（与 check_doc_drift 同口径）。"""
    import os
    env_root = os.environ.get("DACH_REPO_ROOT", "")
    if env_root and (Path(env_root) / ".tasks").is_dir():
        return Path(env_root)
    code = Path(__file__).resolve().parent.parent      # code/deeparche
    if code.parent.name == "code":
        return code.parent.parent
    return None


def _whitelisted(rel: str) -> str:
    """命中白名单则返回理由；否则返回空串。"""
    for prefix, reason in WHITELIST:
        if rel == prefix or rel.startswith(prefix):
            return reason
    return ""


def _iter_text_files(root: Path):
    """产出 (相对路径, 绝对路径)——**跳过**排除目录/大文件/二进制；可复现排序。"""
    out: list[tuple[str, Path]] = []
    for scan_root in SCAN_ROOTS:
        base = root / scan_root
        if not base.is_dir():
            continue
        for path in base.rglob("*"):
            if not path.is_file():
                continue
            rel_parts = path.relative_to(root).parts
            if any(p in EXCLUDE_DIRS for p in rel_parts[:-1]):
                continue
            out.append((path.relative_to(root).as_posix(), path))
    for name in SCAN_FILES:
        path = root / name
        if path.is_file():
            out.append((name, path))
    return sorted(out)


def scan(root: Path) -> tuple[list[str], list[str], list[str]]:
    """返回 (problems, whitelisted_hits, in_place)。

    `in_place` = "在档"（`live_dir` 存在 ⇒ 未归档）的 face 说明行。
    纯函数式（只读 root），便于测试喂合成树。
    """
    problems: list[str] = []
    whitelisted: list[str] = []
    in_place: list[str] = []

    active = {name: spec for name, spec in FACES.items()
              if not (root / spec["live_dir"]).is_dir()}
    for name, spec in FACES.items():
        if name not in active:
            in_place.append(f"{name}（在档：{spec['live_dir']} 存在——不需检查残留）")

    self_path = Path(__file__).resolve()
    for rel, path in _iter_text_files(root):
        if path.resolve() == self_path:
            continue
        if rel in SELF_REFERENTIAL:
            continue                                    # 判据字符串来源（含测试的反面样本）
        try:
            if path.stat().st_size > MAX_BYTES:
                continue
            raw = path.read_bytes()
        except OSError:
            continue
        if b"\x00" in raw[:4096]:
            continue                                    # 二进制
        try:
            text = raw.decode("utf-8")
        except UnicodeDecodeError:
            continue
        for name, spec in active.items():
            for pat in spec["patterns"]:
                for m in pat.finditer(text):
                    line_no = text.count("\n", 0, m.start()) + 1
                    reason = _whitelisted(rel)
                    entry = (f"[{name}] {rel}:{line_no}: `{m.group(0)}`")
                    if reason:
                        whitelisted.append(f"{entry} —— 白名单：{reason}")
                    else:
                        problems.append(
                            f"{entry}\n        （归档面 `{name}` 的活引用——"
                            f"删除或改写；确需保留请在守卫 WHITELIST 具名登记+理由）")
    return problems, whitelisted, in_place


def main() -> int:
    root = _repo_root()
    if root is None:
        print("⚠ 无法确定仓库根（既无 DACH_REPO_ROOT 也不在 <repo>/code/deeparche 布局）"
              "——跳过归档面残留检查")
        return 0
    print("归档面零残留守卫（展示层可加载/可卸载）")
    print(f"  仓库根：{root}")
    print(f"  归档面：{' · '.join(sorted(FACES))}"
          f"（在档即自动放行——恢复演练无需改守卫）")
    print(f"  排除目录：{' '.join(sorted(EXCLUDE_DIRS))}")
    print(f"  判据来源文件（跳过）：{' · '.join(SELF_REFERENTIAL)}")
    print(f"  白名单：{len(WHITELIST)} 条（每条附理由）")

    problems, whitelisted, in_place = scan(root)
    for line in in_place:
        print(f"  ⏭️  {line}")
    for line in whitelisted:
        print(f"  ⚠️  {line}")
    if problems:
        print()
        for p in problems:
            print(f"  ❌ {p}")
        print(f"\n❌ 发现 {len(problems)} 处归档面残留"
              f"（零残留是归档的验收条件——见 .tasks/PLAN/目录职责清理与展示层可控发行-20261001.md 步骤 2）")
        return 1
    print(f"  ✅ 归档面零残留（白名单命中 {len(whitelisted)} 处，已逐条列明理由）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
