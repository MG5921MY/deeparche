#!/usr/bin/env python3
"""多构建发行守卫（2026-10-01）——**声明（`dist.toml`）vs 仓库 vs 实际 wheel** 三方一致。

判据来源：`.tasks/PLAN/发行包形态决策-单包预留多构建-20260923.md` §二 六条预留原则。
本守卫**读 `dist.toml`**（与打包器 `build_dists.py` 同一解析函数——路径单一），
把"原则"变成机械判据；任何一条不成立即红。

判据（逐条可实测）
  ── A 声明级（**始终检查**——不需要产物）────────────────────────────────
  A1 所有权无交集/无重复（原则①）
  A2 依赖方向不倒置 + 无环（原则②）
  A3 公开 API 归属无双份（原则⑥）
  A4 版本来源可解析（原则③——唯一来源）
  A5 **源码侧无遗漏/无交集**：仓库里"可能入包"的每个文件恰好属于一个 dist
  A6 每个 `owns` 声明都能解析到 ≥1 个真实文件（无空声明）
  A7 根 `pyproject.toml` 的 wheel 目标只落在**一个** dist 内（manifest 全局）
  A8 三方依赖总集 = 根 `[project] dependencies`（无遗漏/无新增）

  ── B 产物级（`dist/<id>-<version>-*.whl` 存在时**追加检查**）────────────
  B1 每个 wheel 的每条记录恰好被一个 dist 声明覆盖（无交集/无遗漏）
  B2 两个 wheel 之间**无相同记录**（文件所有权不重叠——原则①）
  B3 wheel 实际记录集合 == 该 dist 声明的文件集合（无遗漏/无多打）
  B4 所有 wheel `Version` 相同，且 == 包内 `__version__`（原则③ 同车）
  B5 `Requires-Dist` 钉同版本（`deeparche-platform==<version>`）
  B6 顶层 `deeparche/__init__.py` **只在 platform wheel**（禁双份——原则⑥）
  B7 `entry_points.txt` == 声明的 `[dist.scripts]`

用法（在 `code/deeparche` 目录）：
    python scripts/build_dists.py        # 先产出 wheel（B 段才有对象）
    python scripts/check_dist_manifest.py
    # 可选：--dist-dir <目录>

退出码：0 = 通过；1 = 违规（逐条打印 + 修复提示）。
"""
from __future__ import annotations

import argparse
import re
import sys
import tomllib
import zipfile
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

sys.path.insert(0, str(Path(__file__).resolve().parent))

from build_dists import (  # noqa: E402
    NON_SHIPPING,
    PKG,
    REPO,
    ROOT_PYPROJECT,
    ManifestError,
    check_direction,
    check_ownership,
    check_public_api,
    is_excluded,
    is_release_excluded,
    load_manifest,
    read_version,
    resolve_files,
)

INSTALL_PREFIX_OF_PKG = "deeparche"


def candidate_sources(manifest: dict, pkg: Path = PKG,
                      repo: Path = REPO) -> dict[str, Path]:
    """仓库里**可能入包**的源文件 → 安装路径（A5 的"全集"）。

    规则与打包器一致（同一 `[sources]` 映射 + 同一排除表）：
    包内默认 `code/deeparche/<rel>` → `deeparche/<rel>`；包外按 `[sources]` 映射。
    """
    out: dict[str, Path] = {}
    for f in sorted(pkg.rglob("*")):
        if not f.is_file():
            continue
        rel = f.relative_to(pkg)
        if rel.parts[0] in ("tests", "scripts"):
            continue                                    # 测试/脚本不进发行包
        if is_excluded(rel):
            continue
        install_path = f"{INSTALL_PREFIX_OF_PKG}/{rel.as_posix()}"
        if is_release_excluded(install_path, manifest):
            continue
        out[install_path] = f
    for key, src_rel in (manifest.get("sources") or {}).items():
        src = repo / src_rel
        if src.is_dir():
            if not key.endswith("/"):
                continue
            for f in sorted(src.rglob("*")):
                if not f.is_file():
                    continue
                rel = f.relative_to(src)
                if is_excluded(rel):
                    continue
                install_path = key + rel.as_posix()
                if is_release_excluded(install_path, manifest):
                    continue
                out[install_path] = f
        elif src.is_file():
            if not is_release_excluded(key, manifest):
                out[key] = src
    return out


def check_manifest(manifest: dict, pkg: Path = PKG,
                   repo: Path = REPO,
                   root_pyproject: Path | None = None) -> tuple[list[str], str]:
    """A 段：声明 vs 仓库。返回 (problems, version)。

    `pkg` / `repo` / `root_pyproject` 可注入——便于测试喂合成树（真实调用用默认值）。
    """
    root_pyproject = root_pyproject or ROOT_PYPROJECT
    problems = list(check_ownership(manifest))
    problems += check_direction(manifest)
    problems += check_public_api(manifest)
    version = ""
    try:
        version = read_version(manifest, repo)
    except ManifestError as exc:
        problems.append(str(exc))

    # A5/A6：源码侧无遗漏 / 无空声明
    owned: dict[str, str] = {}
    for dist in manifest["dist"]:
        try:
            files = resolve_files(dist, manifest, pkg=pkg, repo=repo)
        except ManifestError as exc:
            problems.append(str(exc))
            continue
        if not files:
            problems.append(f"[空声明] dist `{dist['id']}` 的 owns 未解析到任何文件")
        for install_path in files:
            if install_path in owned:
                problems.append(
                    f"[源码交集] `{install_path}` 同时被 `{owned[install_path]}` 与 "
                    f"`{dist['id']}` 声明（原则① 文件所有权不重叠）")
            owned[install_path] = dist["id"]
    for install_path, src in candidate_sources(manifest, pkg, repo).items():
        if install_path not in owned:
            problems.append(
                f"[源码遗漏] `{install_path}`（源 {src.relative_to(repo).as_posix()}）"
                f"不属于任何 dist——既未发行也无归档声明（原则① 无遗漏）")

    # A7：根 pyproject 的 wheel 目标必须只落在一个 dist
    try:
        py = tomllib.loads(root_pyproject.read_text(encoding="utf-8"))
        target = py.get("tool", {}).get("hatch", {}).get(
            "build", {}).get("targets", {}).get("wheel", {})
        only_include = target.get("only-include") or []
        owned_dirs = [d["id"] for d in manifest["dist"]
                      for item in d["owns"] if item.endswith("/")
                      and any(str(inc).replace("\\", "/").endswith(
                          item.rstrip("/")) for inc in only_include)]
        if len(set(owned_dirs)) != len(set(only_include)) or not only_include:
            problems.append(
                f"[pyproject 漂移] 根 pyproject 的 wheel 目标 {only_include} "
                f"未精确落在单个 dist（命中 {sorted(set(owned_dirs))}）——"
                f"应等于某一个 dist 的 owns 目录")
    except Exception as exc:                            # noqa: BLE001
        problems.append(f"[pyproject 读取失败] {exc}")

    # A8：三方依赖总集 == 根 [project] dependencies
    union = [d for dist in manifest["dist"] for d in dist.get("third_party", [])]
    try:
        declared = list(tomllib.loads(
            root_pyproject.read_text(encoding="utf-8"))["project"]["dependencies"])
        missing = [d for d in declared if d not in union]
        extra = [d for d in union if d not in declared]
        if missing:
            problems.append(f"[依赖未归属] 根 dependencies 未出现在任何 dist：{missing}")
        if extra:
            problems.append(f"[依赖虚声明] dist 声明了根 dependencies 之外的依赖：{extra}")
        if len(union) != len(set(union)):
            problems.append(f"[依赖重复声明] {sorted({d for d in union if union.count(d) > 1})}")
    except Exception as exc:                            # noqa: BLE001
        problems.append(f"[依赖比对失败] {exc}")
    return problems, version


def _wheel_records(wheel: Path) -> tuple[dict[str, bytes], str, list[str]]:
    """读 wheel：返回 ({包内路径: 内容}, METADATA 文本, entry_points 行)。"""
    packages: dict[str, bytes] = {}
    metadata = ""
    entry_lines: list[str] = []
    with zipfile.ZipFile(wheel) as z:
        for name in z.namelist():
            if name.endswith("/"):
                continue
            if ".dist-info/" in name:
                if name.endswith("/METADATA"):
                    metadata = z.read(name).decode("utf-8", "replace")
                elif name.endswith("/entry_points.txt"):
                    entry_lines = [ln.strip() for ln in
                                   z.read(name).decode("utf-8", "replace").splitlines()
                                   if ln.strip() and not ln.strip().startswith("[")]
                continue
            packages[name] = z.read(name)
    return packages, metadata, entry_lines


def check_wheels(manifest: dict, version: str, dist_dir: Path
                 ) -> tuple[list[str], list[str]]:
    """B 段：声明 vs 实际 wheel。返回 (problems, notes)。"""
    problems: list[str] = []
    notes: list[str] = []
    wheels: dict[str, Path] = {}
    for dist in manifest["dist"]:
        stem = dist["id"].replace("-", "_")
        found = sorted(dist_dir.glob(f"{stem}-{version}-*.whl"))
        if found:
            wheels[dist["id"]] = found[-1]
    if not wheels:
        notes.append(f"未找到 {version} 的 wheel 产物（{dist_dir}）——"
                     f"B 段（产物级比对）跳过；产出请跑 scripts/build_dists.py")
        return problems, notes

    owned: dict[str, str] = {}
    contents: dict[str, dict[str, bytes]] = {}
    for dist in manifest["dist"]:
        wheel = wheels.get(dist["id"])
        if wheel is None:
            problems.append(f"[产物缺失] dist `{dist['id']}` 无 {version} 的 wheel")
            continue
        records, metadata, entry_lines = _wheel_records(wheel)
        contents[dist["id"]] = records

        # B4 版本同车
        m = re.search(r"^Version:\s*(\S+)\s*$", metadata, re.M)
        got = m.group(1) if m else ""
        if got != version:
            problems.append(f"[版本不同车] {wheel.name} 的 Version={got!r} != "
                            f"包内 __version__={version!r}（原则③）")
        # B5 依赖钉同版本
        for req in dist.get("requires", []):
            pin = f"{req}=={version}"
            if f"Requires-Dist: {pin}" not in metadata.replace("\r", ""):
                problems.append(f"[依赖未钉同版本] {wheel.name} 缺 `Requires-Dist: {pin}`")
        # B7 入口一致
        want = sorted(f"{k} = {v}" for k, v in (dist.get("scripts") or {}).items())
        got_e = sorted(entry_lines)
        if want != got_e:
            problems.append(f"[入口不一致] {wheel.name} entry_points={got_e} "
                            f"≠ 声明 {want}")

        # B1/B2/B3
        expected = set(resolve_files(dist, manifest).keys())
        actual = set(records)
        for path in sorted(actual - expected):
            problems.append(f"[多打] {wheel.name} 含未声明文件 `{path}`")
        for path in sorted(expected - actual):
            problems.append(f"[漏打] {wheel.name} 缺声明文件 `{path}`")
        for path in sorted(actual):
            if path in owned:
                problems.append(f"[文件所有权重叠] `{path}` 同时出现在 "
                                f"`{owned[path]}` 与 `{dist['id']}` 的 wheel（原则①）")
            owned[path] = dist["id"]

    # B6 顶层 __init__ 归 platform（禁双份）
    for dist_id, records in contents.items():
        has = "deeparche/__init__.py" in records
        should = "deeparche/__init__.py" in set(
            resolve_files(next(d for d in manifest["dist"] if d["id"] == dist_id),
                          manifest).keys())
        if has != should:
            problems.append(f"[归属裁定未落地] `{dist_id}` 的 deeparche/__init__.py "
                            f"存在性={has}，声明={should}")
    return problems, notes


def main() -> int:
    ap = argparse.ArgumentParser(description="多构建发行守卫（读 dist.toml）")
    ap.add_argument("--dist-dir", default=str(REPO / "dist"), help="wheel 产物目录")
    args = ap.parse_args()

    manifest = load_manifest()
    print("多构建发行守卫（声明 code/deeparche/dist.toml ↔ 仓库 ↔ wheel）")
    print(f"  dist：{' · '.join(d['id'] for d in manifest['dist'])}")
    print(f"  同车策略：{manifest['release']['train_policy']}")

    problems, version = check_manifest(manifest)
    notes: list[str] = []
    if version:
        w_problems, notes = check_wheels(manifest, version, Path(args.dist_dir))
        problems += w_problems

    for n in notes:
        print(f"  ⏭️  {n}")
    if problems:
        print()
        for p in problems:
            print(f"  ❌ {p}")
        print(f"\n❌ 发现 {len(problems)} 处发行声明不一致"
              f"（判据见 .tasks/PLAN/发行包形态决策-单包预留多构建-20260923.md §二）")
        return 1
    print(f"  ✅ 声明自洽（所有权无交集/无重复 · 依赖方向不倒置 · 无环 · "
          f"公开 API 无双份 · 版本来源唯一 · 源码侧无遗漏）")
    if not notes:
        print(f"  ✅ 产物一致（{version}：无交集 · 无遗漏 · 无重复 · 同版本 · "
              f"依赖钉死 · 顶层归属落地）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
