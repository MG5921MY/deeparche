#!/usr/bin/env python3
"""多构建发行打包器（2026-10-01）——按 `dist.toml` 产出多个 wheel。

判据来源（**不得擅自改**）：`.tasks/PLAN/发行包形态决策-单包预留多构建-20260923.md`
§二 六条预留原则；`dist.toml` 是**唯一**的发行声明（包归属 / 依赖 / 版本来源 /
公开 API 归属），本脚本与守卫 `scripts/check_dist_manifest.py` **都读它**。

形态（单代码树、同版本列车——**不拆仓库**）：
    仓库根/
      code/deeparche/dist.toml        ← 发行声明（单一来源）
      code/deeparche/...              ← 唯一的代码树
      build/dists/<id>/               ← 暂存（生成 pyproject + 归属文件副本）
      dist/<wheel>                    ← 产物

用法（在 `code/deeparche` 目录）：
    python scripts/build_dists.py                 # 产出全部 dist 的 wheel
    python scripts/build_dists.py --only deeparche-platform
    python scripts/build_dists.py --no-clean      # 保留暂存目录（排查用）

依赖：**hatchling** + **build**（构建期工具，不属运行期依赖；本仓库 `.venv` 已具备）。
    缺件时**可见报错**并给出安装指引（不静默降级）。

退出码：0 = 全部成功；1 = 存在失败（逐条打印）。
"""
from __future__ import annotations

import argparse
import re
import shutil
import subprocess
import sys
import tomllib
from pathlib import Path

if hasattr(sys.stdout, "reconfigure"):
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass

SCRIPT = Path(__file__).resolve()
PKG = SCRIPT.parent.parent                 # code/deeparche
CODE = PKG.parent                          # code/
REPO = CODE.parent                         # 仓库根
# 包可达（本仓脚本惯例——`import deeparche.*` 需要 <repo>/code 在 sys.path）
if str(CODE) not in sys.path:
    sys.path.insert(0, str(CODE))
DIST_TOML = PKG / "dist.toml"
ROOT_PYPROJECT = REPO / "pyproject.toml"
STAGE_ROOT = REPO / "build" / "dists"
OUT_ROOT = REPO / "dist"

# 不入包（与根 pyproject `[tool.hatch.build] exclude` 同口径 + 解释器产物）
EXCLUDE_DIRS = {"__pycache__", ".deeparche", ".ruff_cache", ".pytest_cache"}
EXCLUDE_SUFFIXES = (".pyc", ".pyo", ".png")
# 运行时数据（`.gitignore` 同口径——hatchling 走 VCS 忽略规则会自动跳过，
# 本打包器自己走目录树，必须显式排除；实测踩到：`product/cli/.deeparche_history`
# 被误打包，比参考整装多出 1 个文件）
EXCLUDE_PREFIXES = (".deeparche",)
# 非发行文件（构建元数据——随仓库走，不进 wheel；守卫的"源码侧无遗漏"
# 候选集排除它，理由同上）
NON_SHIPPING = {"dist.toml"}


def is_excluded(rel: Path) -> bool:
    """路径是否不入包（目录名 / 运行时数据前缀 / 后缀 / 构建元数据）。"""
    if any(part in EXCLUDE_DIRS for part in rel.parts):
        return True
    if any(part.startswith(EXCLUDE_PREFIXES) for part in rel.parts):
        return True
    if rel.suffix in EXCLUDE_SUFFIXES or rel.name.endswith(".pyc"):
        return True
    return rel.name in NON_SHIPPING


def release_excludes(manifest: dict) -> tuple[str, ...]:
    """`[release].exclude`（安装路径前缀/精确文件；空 = 无排除）。"""
    raw = (manifest.get("release") or {}).get("exclude") or ()
    if isinstance(raw, str) or any(not isinstance(x, str) or not x.strip()
                                   for x in raw):
        raise ManifestError("[release.exclude] 必须是非空字符串数组")
    return tuple(x.strip() for x in raw)


def is_release_excluded(install_path: str, manifest: dict) -> bool:
    """安装路径是否被 `[release].exclude` 排除（唯一真源）。"""
    for item in release_excludes(manifest):
        if item.endswith("/"):
            if install_path.startswith(item):
                return True
        elif install_path == item:
            return True
    return False


class ManifestError(RuntimeError):
    """发行声明不可解析 / 与仓库实际不一致（守卫与打包器共用）。"""


# ── 声明读取 ────────────────────────────────────────────────────────────────
def load_manifest(path: Path | None = None) -> dict:
    """读发行声明（`dist.toml`）——守卫与本脚本共用（路径单一）。"""
    p = path or DIST_TOML
    return tomllib.loads(p.read_text(encoding="utf-8"))


def read_version(manifest: dict, repo: Path | None = None) -> str:
    """按 `release.version_source` 读版本（**唯一来源**——禁第二处）。

    形态 `"<相对仓库根的路径>::<变量名>"`；用正则读文本（不执行包代码）。
    """
    root = repo or REPO
    spec = manifest["release"]["version_source"]
    rel, _, var = spec.partition("::")
    text = (root / rel).read_text(encoding="utf-8")
    found = re.findall(rf'^{re.escape(var)}\s*=\s*"([^"]+)"', text, re.M)
    if len(found) != 1:
        raise ManifestError(
            f"[版本来源] 不可解析（{spec}）：命中 {len(found)} 处"
            f"——version_source 必须指向唯一一行")
    return found[0]


def _source_for(item: str, manifest: dict, pkg: Path, repo: Path) -> tuple[Path, str]:
    """解析一条 `owns` 项 → (仓库源路径, 安装路径前缀)。

    优先 `[sources]` 映射（**最长前缀**命中），否则按默认规则
    `deeparche/<rest>` ← `code/deeparche/<rest>`。
    """
    best_key = ""
    for key in manifest.get("sources", {}):
        if (item == key or item.startswith(key)) and len(key) > len(best_key):
            best_key = key
    if best_key:
        return repo / manifest["sources"][best_key], item
    return pkg / item[len("deeparche/"):], item


def resolve_files(dist: dict, manifest: dict,
                  pkg: Path | None = None, repo: Path | None = None
                  ) -> dict[str, Path]:
    """展开一个 dist 的文件清单：`{安装相对路径: 仓库源文件}`（**同一解析**供守卫复用）。

    安装相对路径 = wheel 内相对 site-packages 的路径（如 `deeparche/core/loop.py`）。
    """
    p = pkg or PKG
    r = repo or REPO
    out: dict[str, Path] = {}
    for item in dist["owns"]:
        src, dest = _source_for(item, manifest, p, r)
        if not src.exists():
            raise ManifestError(
                f"[源缺失] dist `{dist['id']}` 的 owns 项 `{item}` 解析到不存在的源：{src}")
        if src.is_dir():
            if not dest.endswith("/"):
                raise ManifestError(
                    f"[前缀形态] dist `{dist['id']}`：目录源 `{item}` 的安装前缀"
                    f"必须以 `/` 结尾")
            for f in sorted(src.rglob("*")):
                if not f.is_file():
                    continue
                rel = f.relative_to(src)
                if is_excluded(rel):
                    continue
                install_path = dest + rel.as_posix()
                if is_release_excluded(install_path, manifest):
                    continue
                out[install_path] = f
        else:
            if not is_release_excluded(dest, manifest):
                out[dest] = src
    return out


def check_ownership(manifest: dict) -> list[str]:
    """声明级自洽：所有权无交集 / 无重复 / 前缀非空（原则①）。

    纯声明检查（不需要产物）——守卫与打包器共用。
    """
    problems: list[str] = []
    seen: dict[str, str] = {}
    for dist in manifest["dist"]:
        for item in dist["owns"]:
            if item in seen:
                problems.append(f"[所有权重复] `{item}` 同时属于 "
                                f"`{seen[item]}` 与 `{dist['id']}`")
            seen[item] = dist["id"]
    ids = [d["id"] for d in manifest["dist"]]
    if len(set(ids)) != len(ids):
        problems.append(f"[dist id 重复] {ids}")
    return problems


LAYER_RANK = {"core": 0, "llm": 1, "orch": 2, "builtin": 2, "product": 3}


def dist_layer(dist: dict) -> int:
    """dist 的层级序号（取所属 import 包的最高层——用于依赖方向判定）。"""
    ranks = []
    for pkg_name in dist.get("import_packages", []):
        top = pkg_name.split(".")[1] if "." in pkg_name else pkg_name
        if top in LAYER_RANK:
            ranks.append(LAYER_RANK[top])
    return max(ranks) if ranks else -1


def check_direction(manifest: dict) -> list[str]:
    """依赖方向（原则②）：`requires` 必须指向**更低层**的 dist，且无环。

    倒置（如 `deeparche-platform` 依赖 `deeparche`）即失败。
    """
    problems: list[str] = []
    by_id = {d["id"]: d for d in manifest["dist"]}
    for dist in manifest["dist"]:
        for req in dist.get("requires", []):
            if req not in by_id:
                problems.append(f"[依赖不存在] `{dist['id']}` 依赖未声明的 `{req}`")
                continue
            if dist_layer(by_id[req]) >= dist_layer(dist):
                problems.append(
                    f"[依赖方向倒置] `{dist['id']}`（层 {dist_layer(dist)}）依赖 "
                    f"`{req}`（层 {dist_layer(by_id[req])}）——发行层不得倒置"
                    f"（原则②：core → llm → orch/builtin → product）")
    # 环检测（DFS）
    graph = {d["id"]: list(d.get("requires", [])) for d in manifest["dist"]}
    WHITE, GRAY, BLACK = 0, 1, 2
    color = {k: WHITE for k in graph}
    cycles: list[str] = []

    def dfs(node: str, path: list[str]) -> None:
        color[node] = GRAY
        path.append(node)
        for nxt in graph.get(node, []):
            if nxt not in color:
                continue
            if color[nxt] == GRAY:
                cycles.append(" → ".join(path[path.index(nxt):] + [nxt]))
            elif color[nxt] == WHITE:
                dfs(nxt, path)
        path.pop()
        color[node] = BLACK

    for node in graph:
        if color[node] == WHITE:
            dfs(node, [])
    if cycles:
        problems.append(f"[依赖成环] {cycles}（原则③ 同车依赖不得成环）")
    return problems


def check_public_api(manifest: dict) -> list[str]:
    """公开 API 归属（原则⑥）：同一**符号面**不得在两档同时登记。

    键 = 声明条目的 `模块::符号面` 部分（去掉括号里的说明文字）。同一模块可以
    被两档各持有**不同**符号段（如顶层惰性表 `_LAZY[core|llm|orch|builtin]`
    与 `_LAZY[product]`）——那是显式裁定，不算双份；**同一键**出现两次才是。
    """
    problems: list[str] = []
    seen: dict[str, str] = {}
    for dist in manifest["dist"]:
        for api in dist.get("public_api", []):
            key = api.split("（")[0].strip()
            if key in seen:
                problems.append(f"[公开 API 双份] `{key}` 同时归 "
                                f"`{seen[key]}` 与 `{dist['id']}`（禁双份）")
            seen[key] = dist["id"]
    return problems


# ── 暂存与构建 ──────────────────────────────────────────────────────────────
def _q(s: str) -> str:
    """TOML 基本字符串转义（依赖串里含 `; python_version < "3.11"` 这类引号）。"""
    return '"' + str(s).replace("\\", "\\\\").replace('"', '\\"') + '"'


def _gen_pyproject(dist: dict, manifest: dict, version: str, meta: dict) -> str:
    """按声明 + 根项目元数据生成暂存 pyproject（**不手工维护第二份**）。"""
    deps = list(dist.get("third_party", []))
    for req in dist.get("requires", []):
        deps.append(f"{req}=={version}")           # 原则③：同版本硬钉
    lines = [
        "# 由 scripts/build_dists.py 生成——**不要手改**",
        f"# 声明来源：code/deeparche/dist.toml（dist id = {dist['id']}）",
        "",
        "[build-system]",
        'requires = ["hatchling"]',
        'build-backend = "hatchling.build"',
        "",
        "[project]",
        f"name = {_q(dist['id'])}",
        f"version = {_q(version)}",
        f"description = {_q(dist['summary'])}",
        'readme = "README.md"',
        f"requires-python = {_q(meta.get('requires-python', '>=3.10'))}",
        "dependencies = [",
    ]
    lines += [f"    {_q(d)}," for d in deps]
    lines += ["]", ""]
    if dist.get("scripts"):
        lines += ["[project.scripts]"]
        lines += [f"{k} = {_q(v)}" for k, v in dist["scripts"].items()]
        lines += [""]
    lines += [
        "[tool.hatch.build.targets.wheel]",
        'packages = ["deeparche"]',
        "",
    ]
    return "\n".join(lines)


def stage_dist(dist: dict, manifest: dict, version: str, meta: dict,
               stage_root: Path | None = None, pkg: Path | None = None,
               repo: Path | None = None) -> tuple[Path, int]:
    """暂存一个 dist：生成 pyproject + 复制归属文件。返回 (暂存目录, 文件数)。"""
    r = repo or REPO
    stage = (stage_root or STAGE_ROOT) / dist["id"]
    if stage.exists():
        shutil.rmtree(stage)
    (stage / "deeparche").mkdir(parents=True, exist_ok=True)
    shutil.copy2(r / "README.md", stage / "README.md")
    (stage / "pyproject.toml").write_text(
        _gen_pyproject(dist, manifest, version, meta), encoding="utf-8")
    files = resolve_files(dist, manifest, pkg=pkg, repo=r)
    for rel, src in files.items():
        dest = stage / rel
        dest.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dest)
    return stage, len(files)


def build_dist(dist: dict, manifest: dict, version: str, meta: dict,
               python: str, out_root: Path | None = None) -> Path:
    """暂存并构建一个 dist 的 wheel，返回 wheel 路径。"""
    stage, n = stage_dist(dist, manifest, version, meta)
    out = out_root or OUT_ROOT
    out.mkdir(parents=True, exist_ok=True)
    print(f"  · 暂存 {dist['id']}：{n} 个文件 → {stage}")
    from deeparche.core.environment import NO_WINDOW_FLAGS
    r = subprocess.run(
        [python, "-m", "build", "--wheel", "--no-isolation",
         "--outdir", str(out), str(stage)],
        capture_output=True, text=True, encoding="utf-8", errors="replace",
        creationflags=NO_WINDOW_FLAGS)
    if r.returncode != 0:
        print((r.stdout or "")[-1500:])
        print((r.stderr or "")[-1500:], file=sys.stderr)
        raise SystemExit(f"❌ 构建失败：{dist['id']}（见上）")
    tail = [ln for ln in (r.stdout or "").splitlines() if "Successfully built" in ln]
    for ln in tail:
        print(f"  ✓ {ln.strip()}")
    wheels = sorted(out.glob(f"{dist['id'].replace('-', '_')}-{version}-*.whl"))
    if not wheels:
        raise SystemExit(f"❌ 未找到产物：{out}/{dist['id']}-{version}-*.whl")
    return wheels[-1]


def main() -> int:
    ap = argparse.ArgumentParser(description="多构建发行打包器（读 dist.toml）")
    ap.add_argument("--only", default=None, help="只构建指定 dist id")
    ap.add_argument("--no-clean", action="store_true", help="保留暂存目录")
    ap.add_argument("--python", default=sys.executable, help="构建用解释器")
    args = ap.parse_args()

    try:
        import hatchling  # noqa: F401
        import build  # noqa: F401
    except ImportError as exc:
        raise SystemExit(
            f"❌ 缺少构建期工具（{exc.name}）——安装：\n"
            f'    pip install hatchling build\n'
            f'  或用本仓库 .venv：.venv/Scripts/python.exe scripts/build_dists.py')

    manifest = load_manifest()
    try:
        version = read_version(manifest)
    except ManifestError as exc:
        print(f"  ❌ {exc}")
        return 1
    meta = tomllib.loads(ROOT_PYPROJECT.read_text(encoding="utf-8"))["project"]

    print("多构建发行打包（声明来源 code/deeparche/dist.toml）")
    print(f"  版本：{version}（来源 {manifest['release']['version_source']}）")
    print(f"  同车策略：{manifest['release']['train_policy']}")
    problems = check_ownership(manifest) + check_direction(manifest) \
        + check_public_api(manifest)
    if problems:
        for p in problems:
            print(f"  ❌ {p}")
        return 1

    dists = manifest["dist"]
    if args.only:
        dists = [d for d in dists if d["id"] == args.only]
        if not dists:
            raise SystemExit(f"❌ 未声明的 dist id：{args.only}")

    built: list[Path] = []
    for dist in dists:
        built.append(build_dist(dist, manifest, version, meta, args.python))

    if not args.no_clean:
        for dist in dists:
            shutil.rmtree(STAGE_ROOT / dist["id"], ignore_errors=True)

    print("\n产物：")
    for w in built:
        print(f"  {w}")
    print("\n下一步（冒烟 + 守卫）："
          "\n  python scripts/check_dist_manifest.py"
          "\n  （干净虚拟环境两条冒烟见 docs/private/发行矩阵-多构建-20261001.md）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
