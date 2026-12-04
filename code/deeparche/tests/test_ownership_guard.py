#!/usr/bin/env python3
"""测试归属守卫的红/绿自测（2026-10-06 · W3-1）——守卫本身的**双向验证**。

覆盖（合成树为主，真实树只在末尾做"声明完备"与"现状绿"两断言）：
- 绿：合成树齐备（声明 == 测试文件，活模块都有测试）⇒ 无问题；
- O1 红：多一个未声明的 `test_*.py` ⇒ 命中 `[未声明]`；声明了不存在的文件 ⇒ `[声明失效]`；
- O2 红：测试声明指向**已归档**模块（`code/archived/<face>/` 内有包）⇒ 命中 `[归档残留]`；
       撤销该项 ⇒ 转绿；模块在档（活树里存在）⇒ 自动放行；
- O3 红：新增活模块无测试无豁免 ⇒ `[存活无测]`；给豁免（带理由）⇒ 绿；
       豁免**不写理由** ⇒ `[豁免无理由]`；豁免**冗余/过期** ⇒ `[豁免冗余]`/`[豁免过期]`；
- O4 红：模块落在打包器候选集内却不在 `dist.toml` 的 `owns` 覆盖中 ⇒ `[同源无依据]`；
       `dist.toml` 不可核验 ⇒ `[同源不可核验]`（不静默降级）；
- 真实树：声明 key 集合 == `tests/test_*.py` 集合（**完备**），且守卫现状绿。

运行：python tests/test_ownership_guard.py
"""

import os
import sys
import tempfile
import tomllib
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）

from deeparche.scripts.check_test_ownership import (  # noqa: E402
    DECL_REL,
    Layout,
    scan,
)

# 合成树的发行声明（owns 覆盖 core/ 与 product/——与真仓库同构）
_DIST_TOML = """\
schema = 1

[[dist]]
id = "deeparche-platform"
owns = [
    "deeparche/__init__.py",
    "deeparche/core/",
    "deeparche/product/",
]
"""

# 合成树的基准声明：包根 + core + product 三个活模块各有一个测试
_BASE_DECL = {
    "test_root_smoke.py": "deeparche",
    "test_core_smoke.py": "deeparche.core",
    "test_product_smoke.py": "deeparche.product",
}
_DECL_NAME = DECL_REL.name             # ownership.toml
_DECL_PATH = "code/deeparche/tests/" + _DECL_NAME


def _decl(pairs: dict, exemptions: dict | None = None) -> str:
    """渲染一份归属声明文本。"""
    lines = ["schema = 1", "", "[tests]"]
    for name, module in pairs.items():
        lines.append(f'"{name}" = "{module}"')
    if exemptions is not None:
        lines.append("")
        lines.append("[exemptions]")
        for name, reason in exemptions.items():
            lines.append(f'"{name}" = "{reason}"')
    return "\n".join(lines) + "\n"


def _tree(files: dict[str, str]) -> Layout:
    """构造合成仓库树（键 = 相对仓库根的路径，值 = 文本内容）。

    布局与真仓库同构：`<root>/code/deeparche/**` + `<root>/code/archived/**`。
    """
    root = Path(tempfile.mkdtemp(prefix="test_ownership_"))
    for rel, text in files.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")
    return Layout(pkg=root / "code" / "deeparche", repo=root)


def _base(files: dict[str, str] | None = None,
          pairs: dict | None = None,
          exemptions: dict | None = None) -> dict[str, str]:
    """齐备的合成树：包根/core/product 三个活模块各有一个测试。"""
    out = {
        "code/deeparche/__init__.py": "",
        "code/deeparche/dist.toml": _DIST_TOML,
        "code/deeparche/core/__init__.py": "",
        "code/deeparche/product/__init__.py": "",
        "code/deeparche/tests/__init__.py": "",
        "code/deeparche/tests/test_root_smoke.py": "# 包根测试\n",
        "code/deeparche/tests/test_core_smoke.py": "# core 测试\n",
        "code/deeparche/tests/test_product_smoke.py": "# product 测试\n",
        _DECL_PATH: _decl(_BASE_DECL if pairs is None else pairs, exemptions),
    }
    out.update(files or {})
    return out


def _joined(res) -> str:
    return "\n".join(res.problems)


def test_guard_green_on_synthetic_tree():
    """绿：声明完备 + 活模块都有测试 ⇒ 无问题。"""
    res = scan(_tree(_base()))
    assert res.problems == [], res.problems
    assert res.stats["tests_files"] == 3 and res.stats["declared"] == 3, res.stats
    print("✅ 守卫：齐备合成树绿")


def test_guard_red_on_undeclared_test_file():
    """O1 红：新增测试文件不声明 ⇒ 命中 [未声明]。"""
    res = scan(_tree(_base({"code/deeparche/tests/test_new_face.py": "# 新测试\n"})))
    assert "[未声明]" in _joined(res), res.problems
    assert "test_new_face.py" in _joined(res), res.problems
    print("✅ 守卫：未声明测试文件被检出（O1）")


def test_guard_red_on_stale_declaration_entry():
    """O1 红：声明了不存在的测试文件 ⇒ 命中 [声明失效]。"""
    files = _base(pairs={**_BASE_DECL, "test_gone.py": "deeparche.core"})
    res = scan(_tree(files))
    assert "[声明失效]" in _joined(res), res.problems
    assert "test_gone.py" in _joined(res), res.problems
    print("✅ 守卫：声明失效被检出（O1）")


def test_guard_red_on_archived_module_residue():
    """O2 红：声明指向已归档模块（活树无、`code/archived/` 有）⇒ 命中 [归档残留]。"""
    files = _base(
        {"code/archived/legacy_channel/__init__.py": "# 归档面\n",
         "code/deeparche/tests/test_feishu_legacy.py": "# 该随 feishu 一并归档\n"},
        pairs={**_BASE_DECL, "test_feishu_legacy.py": "deeparche.product.legacy_channel"},
    )
    res = scan(_tree(files))
    assert "[归档残留]" in _joined(res), res.problems
    assert "test_feishu_legacy.py" in _joined(res), res.problems
    assert "code/archived/legacy_channel" in _joined(res), res.problems

    # 撤销（测试随模块一并归档）⇒ 绿
    files.pop("code/deeparche/tests/test_feishu_legacy.py")
    files[_DECL_PATH] = _decl(_BASE_DECL)
    res = scan(_tree(files))
    assert res.problems == [], res.problems
    print("✅ 守卫：归档模块名下的存活测试被检出，撤销后转绿（O2）")


def test_guard_passes_when_module_in_place():
    """O2 放行：模块**在档**（活树内存在）⇒ 归档副本共存也不报（恢复演练）。"""
    files = _base(
        {"code/archived/legacy_channel/__init__.py": "# 归档副本\n",
         "code/deeparche/product/legacy_channel/__init__.py": "",
         "code/deeparche/tests/test_feishu_smoke.py": "# feishu 测试\n"},
        pairs={**_BASE_DECL, "test_feishu_smoke.py": "deeparche.product.legacy_channel"},
    )
    res = scan(_tree(files))
    assert res.problems == [], res.problems
    assert any("在档" in n for n in res.notes), res.notes
    print("✅ 守卫：模块在档 ⇒ 自动放行（恢复演练免改守卫）")


def test_guard_red_on_live_module_without_tests():
    """O3 红：活模块无测试无豁免 ⇒ [存活无测]；加豁免（带理由）⇒ 绿。"""
    files = _base({"code/deeparche/product/newface/__init__.py": ""})
    res = scan(_tree(files))
    assert "[存活无测]" in _joined(res), res.problems
    assert "deeparche.product.newface" in _joined(res), res.problems

    files = _base({"code/deeparche/product/newface/__init__.py": ""},
                  exemptions={"deeparche.product.newface":
                              "纯资产目录——由使用方守卫覆盖（示例集断言）"})
    res = scan(_tree(files))
    assert res.problems == [], res.problems
    print("✅ 守卫：活模块无测被检出，显式豁免（带理由）后转绿（O3）")


def test_guard_red_on_exemption_without_reason():
    """O3 红：豁免不写理由 ⇒ [豁免无理由]。"""
    files = _base({"code/deeparche/product/newface/__init__.py": ""},
                  exemptions={"deeparche.product.newface": "   "})
    res = scan(_tree(files))
    assert "[豁免无理由]" in _joined(res), res.problems
    print("✅ 守卫：空理由豁免被拒（O3）")


def test_guard_red_on_exemption_rot():
    """O3 红：豁免冗余（已有测试）与豁免过期（不是活模块）⇒ 各自命中。"""
    files = _base(exemptions={"deeparche.product": "冗余（已有测试）",
                              "deeparche.gone": "过期（已不存在）"})
    res = scan(_tree(files))
    assert "[豁免冗余]" in _joined(res), res.problems
    assert "[豁免过期]" in _joined(res), res.problems
    print("✅ 守卫：豁免冗余/过期被检出（O3——豁免表不是垃圾桶）")


def test_guard_red_on_module_outside_dist_coverage():
    """O4 红：模块在打包器候选集内、却不在 dist.toml owns 覆盖中 ⇒ [同源无依据]。"""
    files = _base({"code/deeparche/dist.toml": (
        'schema = 1\n\n[[dist]]\nid = "deeparche-platform"\n'
        'owns = ["deeparche/__init__.py", "deeparche/core/"]\n')})
    res = scan(_tree(files))
    assert "[同源无依据]" in _joined(res), res.problems
    assert "deeparche.product" in _joined(res), res.problems
    print("✅ 守卫：与 dist.toml 不同源被检出（O4）")


def test_guard_red_on_missing_dist_toml():
    """O4 红：dist.toml 不可核验 ⇒ 不静默放过。"""
    files = _base()
    files.pop("code/deeparche/dist.toml")
    res = scan(_tree(files))
    assert "[同源不可核验]" in _joined(res), res.problems
    print("✅ 守卫：dist.toml 不可核验时显式报错（O4——不静默降级）")


def test_declaration_is_complete_for_repo():
    """真实树判据①：声明 key 集合 == `tests/test_*.py` 集合（给数字）。"""
    lay = Layout.discover()
    declared = set(tomllib.loads((lay.pkg / DECL_REL).read_text(encoding="utf-8"))["tests"])
    found = {p.name for p in (lay.pkg / "tests").glob("test_*.py")}
    assert found == declared, {
        "未声明": sorted(found - declared), "已消失": sorted(declared - found)}
    assert len(found) >= 130, len(found)
    print(f"✅ 真实树：声明完备（{len(found)} 个 test_*.py 全部声明）")


def test_guard_repo_is_green():
    """真实树现状绿（挂闸门的实际判据）。"""
    res = scan(Layout.discover())
    assert res.problems == [], res.problems
    print("✅ 守卫：真实树绿（"
          f"{res.stats['declared']}/{res.stats['tests_files']} 声明 · "
          f"活模块 {res.stats['live_modules']} · 豁免 {res.stats['exemptions']}）")


if __name__ == "__main__":
    tests = [
        test_guard_green_on_synthetic_tree,
        test_guard_red_on_undeclared_test_file,
        test_guard_red_on_stale_declaration_entry,
        test_guard_red_on_archived_module_residue,
        test_guard_passes_when_module_in_place,
        test_guard_red_on_live_module_without_tests,
        test_guard_red_on_exemption_without_reason,
        test_guard_red_on_exemption_rot,
        test_guard_red_on_module_outside_dist_coverage,
        test_guard_red_on_missing_dist_toml,
        test_declaration_is_complete_for_repo,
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
        print(f"\n测试归属守卫测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n测试归属守卫测试全部通过 ✅（{len(tests)} 项）")
