#!/usr/bin/env python3
"""多构建发行守卫测试（2026-10-01）——守卫本身的**红/绿双向验证**。

覆盖（A 段：声明 ↔ 仓库；全部用**合成树**，不依赖真实仓库状态）：
- 合成树**绿**：两档所有权无交集、无遗漏、方向正确、公开 API 不双份、依赖总集一致；
- 红 · **所有权交集**（同一文件被两档声明——原则①）；
- 红 · **源码遗漏**（仓库里可入包的文件不属于任何 dist——原则①"无遗漏"）；
- 红 · **依赖方向倒置**（底座依赖产品——原则②）；
- 红 · **公开 API 双份**（原则⑥）；
- 红 · **依赖总集漂移**（dist 声明与根 `[project] dependencies` 不一致）；
- **仓库现状 = 绿**（真实声明 + 真实仓库——发行验收条件）。

运行：python tests/test_dist_manifest_guard.py
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）

from deeparche.scripts.check_dist_manifest import check_manifest  # noqa: E402

_PYPROJECT = """\
[project]
name = "deeparche"
dependencies = ["openai==2.52.0", "rich==15.0.0", "prompt-toolkit==3.0.53"]

[tool.hatch.build.targets.wheel]
only-include = ["code/deeparche/product"]
sources = ["code"]
"""

_VERSION_PY = '__version__ = "9.9.9"\n'


def _tree(extra_files: dict[str, str] | None = None) -> Path:
    """合成仓库树（布局与真实一致：<root>/code/deeparche/...）。"""
    root = Path(tempfile.mkdtemp(prefix="dist_guard_"))
    pkg = root / "code" / "deeparche"
    files = {
        "__init__.py": _VERSION_PY,
        "core/__init__.py": "",
        "core/loop.py": "# core\n",
        "product/__init__.py": "",
        "product/cli.py": "# cli\n",
    }
    files.update(extra_files or {})
    for rel, text in files.items():
        p = pkg / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
    (root / "pyproject.toml").write_text(_PYPROJECT, encoding="utf-8")
    return root


def _manifest(**over) -> dict:
    """与真实 dist.toml 同形的合成声明（可逐项覆盖做红演示）。"""
    m = {
        "release": {"version_source": "code/deeparche/__init__.py::__version__",
                    "train_policy": "same-version-same-day"},
        "dist": [
            {"id": "deeparche-platform", "import_packages": ["deeparche.core"],
             "owns": ["deeparche/__init__.py", "deeparche/core/"],
             "requires": [], "third_party": ["openai==2.52.0", "rich==15.0.0"],
             "public_api": ["deeparche.__init__::_LAZY[core]"], "scripts": {}},
            {"id": "deeparche", "import_packages": ["deeparche.product"],
             "owns": ["deeparche/product/"],
             "requires": ["deeparche-platform"],
             "third_party": ["prompt-toolkit==3.0.53"],
             "public_api": ["deeparche.product::__all__"],
             "scripts": {"deeparche": "deeparche.product.cli:main"}},
        ],
    }
    for k, v in over.items():
        if k == "dist":
            m["dist"] = v
        else:
            m[k] = v
    return m


def _run(manifest: dict, root: Path):
    return check_manifest(manifest, pkg=root / "code" / "deeparche", repo=root,
                          root_pyproject=root / "pyproject.toml")


def test_green_on_synthetic_tree():
    """绿：合成树声明自洽（无交集/无遗漏/方向正确/依赖一致）。"""
    root = _tree()
    problems, version = _run(_manifest(), root)
    assert problems == [], problems
    assert version == "9.9.9", version
    print("✅ 守卫：合成树绿（版本来源解析 + 无交集/无遗漏）")


def test_green_on_release_excluded_internal_pack():
    """内部测试 pack：可存在于源码树，但被 [release].exclude 排除出发行。"""
    root = _tree({
        "product/channels/packs/internal-test/channel.toml":
            '[channel]\nname = "internal-test"\n',
        "product/channels/packs/internal-test/entry.py": "# probe\n",
    })
    m = _manifest()
    m["release"]["exclude"] = [
        "deeparche/product/channels/packs/internal-test/"]
    problems, _ = _run(m, root)
    assert problems == [], problems

    from deeparche.scripts.build_dists import resolve_files
    files = resolve_files(m["dist"][1], m, pkg=root / "code" / "deeparche",
                          repo=root)
    assert not any("internal-test" in path for path in files), files
    print("✅ 守卫：内部测试 pack 被发行排除（仓库可有、wheel 不带）")


def test_red_on_overlapping_ownership():
    """红：同一文件被两档声明（原则① 文件所有权不重叠）。"""
    root = _tree()
    m = _manifest()
    m["dist"][1]["owns"] = ["deeparche/product/", "deeparche/core/loop.py"]
    problems, _ = _run(m, root)
    assert any("源码交集" in p or "所有权重复" in p for p in problems), problems
    print("✅ 守卫：所有权交集被检出")


def test_red_on_source_omission():
    """红：仓库里可入包的文件不属于任何 dist（原则① 无遗漏）。"""
    root = _tree({"llm/__init__.py": ""})       # 新增一层但声明未覆盖
    problems, _ = _run(_manifest(), root)
    assert any("源码遗漏" in p and "deeparche/llm/" in p for p in problems), problems
    print("✅ 守卫：源码遗漏被检出")


def test_red_on_inverted_direction():
    """红：底座依赖产品（原则② 依赖方向不得倒置）。"""
    root = _tree()
    m = _manifest()
    m["dist"][0]["requires"] = ["deeparche"]
    problems, _ = _run(m, root)
    assert any("依赖方向倒置" in p for p in problems), problems
    print("✅ 守卫：依赖方向倒置被检出")


def test_red_on_duplicate_public_api():
    """红：公开 API 同一符号面双份声明（原则⑥）。"""
    root = _tree()
    m = _manifest()
    m["dist"][1]["public_api"] = ["deeparche.__init__::_LAZY[core]"]
    problems, _ = _run(m, root)
    assert any("公开 API 双份" in p for p in problems), problems
    print("✅ 守卫：公开 API 双份被检出")


def test_red_on_dependency_drift():
    """红：dist 三方依赖总集 != 根 [project] dependencies。"""
    root = _tree()
    m = _manifest()
    m["dist"][1]["third_party"] = ["wcwidth==0.8.2"]     # 少声明 prompt-toolkit
    problems, _ = _run(m, root)
    assert any("依赖未归属" in p for p in problems), problems
    print("✅ 守卫：依赖总集漂移被检出")


def test_red_on_empty_owns():
    """红：owns 指向不存在的源（空声明——原则① 声明必须可解析）。"""
    root = _tree()
    m = _manifest()
    m["dist"][1]["owns"] = ["deeparche/product/", "deeparche/missing/"]
    problems, _ = _run(m, root)
    assert any("源缺失" in p for p in problems), problems
    print("✅ 守卫：不可解析的空声明被检出")


def test_guard_repo_is_green():
    """仓库现状绿（真实声明 + 真实仓库 + 产物若在则一并核对）。"""
    from deeparche.scripts.check_dist_manifest import (
        PKG,
        REPO,
        check_wheels,
        load_manifest,
        read_version,
    )
    manifest = load_manifest()
    problems, version = check_manifest(manifest)
    assert problems == [], problems
    w_problems, _ = check_wheels(manifest, version, REPO / "dist")
    assert w_problems == [], w_problems
    assert (PKG / "dist.toml").is_file()
    print(f"✅ 守卫：仓库现状绿（版本 {version}，声明 ↔ 仓库 ↔ 产物一致）")


if __name__ == "__main__":
    tests = [
        test_green_on_synthetic_tree,
        test_green_on_release_excluded_internal_pack,
        test_red_on_overlapping_ownership,
        test_red_on_source_omission,
        test_red_on_inverted_direction,
        test_red_on_duplicate_public_api,
        test_red_on_dependency_drift,
        test_red_on_empty_owns,
        test_guard_repo_is_green,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 —— 运行器须跑完全部用例
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n多构建发行守卫测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n多构建发行守卫测试全部通过 ✅（{len(tests)} 项）")
