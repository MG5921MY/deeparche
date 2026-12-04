#!/usr/bin/env python3
"""测试归属守卫（2026-10-06 · W3-1）——`tests/ownership.toml` ↔ 仓库 ↔ `dist.toml`。

判据来源：`.tasks/TODO/能力面单源与cwd契约-20261001.md:100-106`（测试归属与清理）。
声明单一来源：`code/deeparche/tests/ownership.toml`（`test_*.py` → 归属模块/能力面）。
发行单一来源：`code/deeparche/dist.toml`（模块面进哪个 wheel / 谁被显式排除）——
本守卫**读它**（`build_dists` 的同一解析函数 + `check_dist_manifest` 的候选集），
**不复制**模块清单（避免"同一信息多处维护"——TODO §三 的根因）。

判据（逐条可实测；任一条命中即红）
  O1 完备性     本表 key 集合 == `tests/test_*.py` 文件名集合
                （新增测试文件不声明 / 声明了不存在的文件 ⇒ 红）
  O2 归档不残留 声明指向的模块不得是**已归档**模块（`code/archived/**` 内有同名包）
                （模块不在活树、归档里却有 ⇒ "归档模块名下仍有存活测试"；
                 若模块**在档**（活树里存在）⇒ 自动放行——恢复演练无需改守卫）
  O3 存活必有测 每个**活模块**必须有测试声明，或在 `[exemptions]` 显式豁免 + 理由
                （活模块 = `<包根>/**` 内含 `__init__.py` 的包，`tests/` 子树除外；
                 豁免过期 / 无理由 / 冗余同样 ⇒ 红——防止豁免表变成垃圾桶）
  O4 同源       本表出现的每个模块路径必须在 `dist.toml` 的 `owns` 覆盖内找到依据，
                或落在打包器**显式排除的非发行面**（`tests/`、`scripts/`——与
                `check_dist_manifest.candidate_sources` 同一判定；不是第二份清单）

用法（在 `code/deeparche` 目录）：
    python scripts/check_test_ownership.py
退出码：0 = 通过；1 = 违规（逐条打印 + 修复提示）。
"""
from __future__ import annotations

import os
import sys
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

SCRIPT = Path(__file__).resolve()
SCRIPTS_DIR = SCRIPT.parent                # code/deeparche/scripts
PKG_DIR = SCRIPTS_DIR.parent               # code/deeparche
DECL_REL = Path("tests") / "ownership.toml"
DIST_TOML = "dist.toml"
INSTALL_PREFIX = "deeparche"

# 与打包器同源（同一解析函数——路径单一；`check_dist_manifest` 同款 sys.path 注入）
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))
from build_dists import load_manifest, resolve_files  # noqa: E402
from check_dist_manifest import candidate_sources  # noqa: E402


@dataclass(frozen=True)
class Layout:
    """扫描布局（可注入——便于测试喂合成树）。"""

    pkg: Path          # 包目录（仓库布局 code/deeparche；WSL 副本 deeparche）
    repo: Path         # 仓库根（归档面/发行声明按仓库布局解析）

    @staticmethod
    def discover(pkg: Path | None = None) -> "Layout":
        """真实布局：包目录由 `__file__` 定位；仓库根优先 DACH_REPO_ROOT。"""
        p = (pkg or PKG_DIR).resolve()
        env_root = os.environ.get("DACH_REPO_ROOT", "")
        if env_root and (Path(env_root) / ".tasks").is_dir():
            return Layout(pkg=p, repo=Path(env_root))
        # 仓库布局：<repo>/code/deeparche；否则取父目录（副本布局的兜底）
        repo = p.parent.parent if p.parent.name == "code" else p.parent
        return Layout(pkg=p, repo=repo)


@dataclass
class Result:
    problems: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    stats: dict[str, int] = field(default_factory=dict)


def live_modules(pkg: Path) -> dict[str, Path]:
    """活模块表：`{模块点分名: 包目录}`——`pkg/**` 内含 `__init__.py` 的包。

    `tests/` 子树不算模块面（测试自身不是被测对象）；`docs/` 是文档资产。
    粒度 = 可导入包（= 归档/冻结时被整体搬运的单元，见 `code/archived/**`）。
    """
    out: dict[str, Path] = {}
    for dirpath, dirnames, filenames in os.walk(pkg):
        dirnames[:] = sorted(d for d in dirnames
                             if d not in ("__pycache__", ".ruff_cache"))
        here = Path(dirpath)
        rel = here.relative_to(pkg)
        if rel.parts and rel.parts[0] in ("tests", "docs"):
            dirnames[:] = []
            continue
        if "__init__.py" not in filenames:
            continue
        name = INSTALL_PREFIX if not rel.parts else \
            f"{INSTALL_PREFIX}." + ".".join(rel.parts)
        out[name] = here
    return out


def archived_packages(layout: Layout) -> dict[str, list[Path]]:
    """归档面包目录表：`{模块末段名: [归档路径…]}`。

    归档面根 = 仓库布局 `code/archived`（或 WSL 副本下的 DACH_REPO_ROOT/code/archived）。
    只收**含 `__init__.py` 的目录**（= 被整体搬运的可导入包）。归档布局**不统一**：
    `archived/webui/` 是包本身（认它自己的名字），`archived/dsh/product/` 是包
    装在以其**路线名**命名的包装目录里（认容器段名）⇒ 直接子目录取自身名、
    更深层取除末段外的段名。这样 `deeparche.product` 不会被 `dsh/product` 误认成归档面。
    """
    roots: list[Path] = []
    for cand in (layout.repo / "code" / "archived", layout.pkg.parent / "archived"):
        if cand.is_dir() and cand not in roots:
            roots.append(cand)
    out: dict[str, list[Path]] = {}
    for root in roots:
        for init in sorted(root.rglob("__init__.py")):
            if "__pycache__" in init.parts:
                continue
            rel = init.parent.relative_to(root)
            names = {rel.parts[0]} if len(rel.parts) == 1 else set(rel.parts[:-1])
            for name in names:
                out.setdefault(name, []).append(init.parent)
    return out


def _install_init(module: str) -> str | None:
    """模块的安装路径（`__init__.py`——与 wheel 内相对路径同口径）。"""
    if module == INSTALL_PREFIX:
        return f"{INSTALL_PREFIX}/__init__.py"
    rel = module[len(INSTALL_PREFIX) + 1:]
    return f"{INSTALL_PREFIX}/{rel.replace('.', '/')}/__init__.py"


def _load_declaration(path: Path) -> dict:
    raw = path.read_bytes()
    if raw[:3] == b"\xef\xbb\xbf":
        raise ValueError(f"{path} 带 UTF-8 BOM——要求无 BOM")
    return tomllib.loads(raw.decode("utf-8"))


def scan(layout: Layout | None = None) -> Result:
    """执行 O1–O4。纯函数式（只读 layout），便于测试喂合成树。"""
    lay = layout or Layout.discover()
    res = Result()
    decl_path = lay.pkg / DECL_REL
    if not decl_path.is_file():
        res.problems.append(f"[声明缺失] {decl_path} 不存在——归属声明是闸门前置条件")
        return res
    try:
        decl = _load_declaration(decl_path)
    except Exception as exc:                            # noqa: BLE001
        res.problems.append(f"[声明不可解析] {exc}")
        return res

    tests = decl.get("tests") or {}
    exemptions = decl.get("exemptions") or {}
    live = live_modules(lay.pkg)
    tests_dir = lay.pkg / "tests"
    found = {p.name for p in tests_dir.glob("test_*.py")}
    declared = set(tests)

    # ── O1 完备性 ──────────────────────────────────────────────────────────
    for name in sorted(found - declared):
        res.problems.append(
            f"[未声明] `tests/{name}` 是存活测试文件，但 {DECL_REL.as_posix()} "
            f"的 [tests] 里没有它\n        （新增测试 ⇒ 在 [tests] 加一行："
            f'"{name}" = "<归属模块>"；归属不明先问"它测的是哪个包"）')
    for name in sorted(declared - found):
        res.problems.append(
            f"[声明失效] [tests] 声明了 `{name}`，但 tests/{name} 不存在"
            f"（改名/删除测试后要同步本表）")
    for name in sorted(declared & found):
        if not isinstance(tests[name], str) or not tests[name].strip():
            res.problems.append(
                f"[声明格式] `{name}` 的值必须是非空字符串（模块点分名）")

    # ── O2 归档不残留 ──────────────────────────────────────────────────────
    archived = archived_packages(lay)
    by_module: dict[str, list[str]] = {}
    for name in sorted(declared):
        if isinstance(tests.get(name), str) and tests[name].strip():
            by_module.setdefault(tests[name], []).append(name)
    for module, files in sorted(by_module.items()):
        if module in live:
            if module.rsplit(".", 1)[-1] in archived:
                res.notes.append(
                    f"在档：`{module}`（活树内存在）——归档副本共存"
                    f"（恢复演练）⇒ 自动放行")
            continue
        leaf = module.rsplit(".", 1)[-1]
        if leaf in archived:
            where = " · ".join(p.relative_to(lay.repo).as_posix()
                               for p in archived[leaf])
            res.problems.append(
                f"[归档残留] 归档模块 `{module}` 名下仍有 {len(files)} 个存活测试："
                f"{', '.join(files)}\n        （归档面：{where}——"
                f"测试随模块一并归档/删除；确需保留请先恢复该模块）")
        else:
            res.problems.append(
                f"[模块缺失] 声明的模块 `{module}` 既不在活树、也不在 "
                f"`code/archived`（拼错？还是模块被删/改名了？）"
                f"\n        涉及测试：{', '.join(files)}")

    # ── O3 存活必有测 ──────────────────────────────────────────────────────
    for module in sorted(live):
        if module in by_module or module in exemptions:
            continue
        res.problems.append(
            f"[存活无测] 活模块 `{module}` 既无测试声明也无豁免"
            f"\n        （加测试：在 [tests] 里指到它；确不需要 ⇒ 在 [exemptions] "
            f"具名登记 + 写理由）")
    for module, reason in sorted(exemptions.items()):
        if module not in live:
            res.problems.append(
                f"[豁免过期] [exemptions] 的 `{module}` 不是活模块"
                f"（已归档/改名/删除）——摘除该条")
        if not isinstance(reason, str) or not reason.strip():
            res.problems.append(f"[豁免无理由] [exemptions] 的 `{module}` 没写理由"
                                f"（空理由 = 违规——豁免不是垃圾桶）")
        if module in by_module:
            res.problems.append(
                f"[豁免冗余] `{module}` 已有测试声明"
                f"（{', '.join(by_module[module])}）——摘除该条豁免")

    # ── O4 同源（dist.toml）────────────────────────────────────────────────
    dist_path = lay.pkg / DIST_TOML
    covered: set[str] = set()
    candidates: set[str] = set()
    if not dist_path.is_file():
        res.problems.append(
            f"[同源不可核验] {dist_path} 不存在——模块面归属无单一来源可比对")
    else:
        try:
            manifest = load_manifest(dist_path)
            for dist in manifest["dist"]:
                covered |= set(resolve_files(dist, manifest,
                                             pkg=lay.pkg, repo=lay.repo))
            candidates = set(candidate_sources(manifest, lay.pkg, lay.repo))
        except Exception as exc:                        # noqa: BLE001
            res.problems.append(f"[同源不可核验] dist.toml 解析失败：{exc}")
    if covered:
        shipping = nonshipping = 0
        # 声明模块 + 豁免模块都要有依据（豁免不是"同源核验的逃生口"）
        for module in sorted(set(by_module) | set(exemptions)):
            if module not in live:
                continue                                # O2 已红——不重复报告
            init = _install_init(module)
            if init in covered:
                shipping += 1
            elif init not in candidates:
                nonshipping += 1                        # 打包器显式排除（tests/、scripts/）
            else:
                res.problems.append(
                    f"[同源无依据] 模块 `{module}`（安装路径 {init}）落在打包器"
                    f"候选集内，却不在 `dist.toml` 任何 dist 的 `owns` 覆盖中"
                    f"——两边必须同源（不是在本表里另立清单）")
        res.stats["shipping"] = shipping
        res.stats["nonshipping"] = nonshipping

    # ── O5 测试契约（禁止生产私有导入）────────────────────────────────────
    _o5_problems, _o5_notes = scan_test_private_imports(lay)
    res.problems.extend(_o5_problems)
    res.notes.extend(_o5_notes)

    res.stats.update({
        "tests_files": len(found),
        "declared": len(declared),
        "live_modules": len(live),
        "exemptions": len(exemptions),
        "archived_roots": sum(len(v) for v in archived.values()),
    })
    return res


def _private_import_baseline(lay: Layout) -> dict:
    path = lay.pkg / "tests" / "private_import_baseline.toml"
    if not path.is_file():
        return {}
    try:
        return tomllib.loads(path.read_text(encoding="utf-8"))
    except Exception:                                    # noqa: BLE001
        return {}


def private_import_keys(lay: Layout) -> list[tuple[str, str, str]]:
    """返回 (file.py, key, 描述) 列表；key 用于 baseline 匹配。"""
    import ast

    out: list[tuple[str, str, str]] = []
    tests_dir = lay.pkg / "tests"
    if not tests_dir.is_dir():
        return out
    for path in sorted(tests_dir.rglob("*.py")):
        if "__pycache__" in path.parts or "support" in path.parts:
            continue
        try:
            tree = ast.parse(path.read_text(encoding="utf-8"))
        except SyntaxError:
            continue
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom):
                module = node.module or ""
                if not module.startswith("deeparche"):
                    continue
                if module == "deeparche.tests" or module.startswith("deeparche.tests."):
                    continue
                if module.split(".")[-1].startswith("_"):
                    out.append((path.name, module.split(".")[-1],
                                f"从 `{module}` 导入私有模块"))
                    continue
                for alias in node.names:
                    if alias.name.startswith("_"):
                        out.append((path.name, alias.name,
                                    f"`{module}.{alias.name}` 是生产私有符号"))
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if not alias.name.startswith("deeparche"):
                        continue
                    parts = alias.name.split(".")
                    if parts[:2] == ["deeparche", "tests"]:
                        continue
                    if any(seg.startswith("_") for seg in parts[1:]):
                        out.append((path.name, parts[-1],
                                    f"`import {alias.name}` 含生产私有模块"))
    return out


def scan_test_private_imports(lay: Layout) -> tuple[list[str], list[str]]:
    """O5：扫描 tests/*.py 的生产私有导入（baseline 已登记 → note）。"""
    baseline = _private_import_baseline(lay)
    problems: list[str] = []
    notes: list[str] = []
    for fname, key, desc in private_import_keys(lay):
        entry = f"{fname}:{key}"
        if entry in baseline:
            notes.append(f"[私有导入·基线] {entry} —— {baseline[entry]}")
        else:
            problems.append(
                f"[私有导入] {fname} {desc}——测试只能依赖公共契约；"
                f"私有夹具放 tests/support/（确需保留 ⇒ 登记 "
                f"tests/private_import_baseline.toml 并写理由）")
    return problems, notes


def main() -> int:
    lay = Layout.discover()
    print("测试归属守卫（声明 tests/ownership.toml ↔ 仓库 ↔ dist.toml）")
    print(f"  包目录：{lay.pkg}")
    print(f"  仓库根：{lay.repo}")
    res = scan(lay)
    s = res.stats
    if s:
        print(f"  测试文件：{s['tests_files']} 个；声明：{s['declared']} 条；"
              f"活模块：{s['live_modules']} 个；豁免：{s['exemptions']} 条")
    if s.get("shipping") is not None:
        print(f"  同源：发行面 {s.get('shipping', 0)} 条（dist.toml owns 覆盖内）· "
              f"非发行面 {s.get('nonshipping', 0)} 条（打包器候选集显式排除："
              f"tests/、scripts/）")
    for n in res.notes:
        print(f"  ⏭️  {n}")
    if res.problems:
        print()
        for p in res.problems:
            print(f"  ❌ {p}")
        print(f"\n❌ 发现 {len(res.problems)} 处归属声明违规"
              f"（判据见 .tasks/TODO/能力面单源与cwd契约-20261001.md:100-106）")
        return 1
    print(f"  ✅ 归属声明自洽（完备 · 归档零残留 · 存活必有测或豁免 · 与 dist.toml 同源）")
    _base = sum(1 for n in res.notes if n.startswith("[私有导入·基线]"))
    print(f"  ✅ 测试契约（tests/ 未登记生产私有导入 0 条；"
          f"基线待清偿 {_base} 条——见 tests/private_import_baseline.toml）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
