#!/usr/bin/env python3
"""平台纯度守卫测试（S1 2026-09-12——ratchet 白名单）。

覆盖（平台/产品分层重构的机械边界，防漂移）：
- `.deeparche` 字面量三态：违规 / 白名单通过 / 白名单过期
- 平台 → 产品导入检出
- 产品子域方向检出（product/orch ↛ product.api；product/api ↛ product.cli）
- 示例契约面守卫（0.7——examples 禁产品内部子系统）
- 当前仓库真实状态通过（白名单与实测一致——ratchet 种子）
"""

import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

sys.path.insert(0, str(Path(__file__).parent.parent / "scripts"))
import check_dependencies as cd  # noqa: E402

_EMPTY_WL = {"deeparche_literals": {}, "platform_imports_product": {}}


def _mk(root: Path, rel: str, text: str) -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(text, encoding="utf-8")


def test_purity_guard_literals():
    """平台 `.deeparche` 字面量：违规/白名单/过期三态。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _mk(root, "orch/a.py", "# 默认写 .deeparche/memory\nx = 1\n")
        _mk(root, "core/b.py", "y = 2\n")

        ok, probs = cd.check_platform_purity(root, _EMPTY_WL)
        assert not ok and any("平台零约定" in p for p in probs), probs

        ok2, probs2 = cd.check_platform_purity(root, {
            "deeparche_literals": {"orch/a.py": 1},
            "platform_imports_product": {}})
        assert ok2, probs2

        ok3, probs3 = cd.check_platform_purity(root, {
            "deeparche_literals": {"orch/a.py": 2},
            "platform_imports_product": {}})
        assert not ok3 and any("白名单过期" in p for p in probs3), probs3
    print("✅ 平台纯度：字面量三态（违规/白名单/过期）")


def test_purity_guard_product_import():
    """平台 → 产品导入检出（from/import 两种形态）。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _mk(root, "orch/a.py",
            "from deeparche.product.orch.config import load_config\n")
        _mk(root, "builtin/b.py", "import deeparche.product.tools\n")

        ok, probs = cd.check_platform_purity(root, _EMPTY_WL)
        assert not ok and sum(1 for p in probs if "平台→产品" in p) == 2, probs
    print("✅ 平台纯度：platform→product 导入检出（两种形态）")


def test_purity_guard_product_subdomain():
    """产品子域方向：product/orch ↛ product.api；product/api ↛ product.cli。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _mk(root, "product/orch/a.py",
            "from deeparche.product.api.commands import x\n")
        _mk(root, "product/api/b.py",
            "from deeparche.product.cli.main import y\n")
        _mk(root, "product/cli/c.py", "z = 3\n")  # 终端层无限制

        ok, probs = cd.check_platform_purity(root, _EMPTY_WL)
        assert not ok and sum(1 for p in probs if "产品子域方向" in p) == 2, probs
    print("✅ 平台纯度：产品子域方向检出（orch↛api / api↛cli）")


def test_product_contract_guard():
    """产品 → 平台契约面守卫（B4——清单外 import 检出；仓库现状通过）。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _mk(root, "product/api/ok.py",
            "from deeparche.orch.runtime import SessionRuntime\n")
        ok, probs = cd.check_product_contract(root)
        assert ok, probs
        _mk(root, "product/api/bad.py",
            "from deeparche.orch.secret_internal import thing\n")
        ok2, probs2 = cd.check_product_contract(root)
        assert not ok2 and any("产品契约面" in p for p in probs2), probs2
    # 仓库现状：产品当前导入面必须全部在契约清单内
    repo_root = Path(__file__).parent.parent
    ok3, probs3 = cd.check_product_contract(repo_root)
    assert ok3, "产品现状应通过契约面守卫：\n" + "\n".join(probs3)
    print("✅ 产品契约面守卫（清单外检出 + 仓库现状通过）")


def test_examples_contract_guard():
    """示例契约面守卫（0.7——examples 禁产品内部子系统；仓库现状通过）。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _mk(root, "examples/product/ok.py",
            "from deeparche.product import assemble_session\n"
            "from deeparche.product.api import ProductRuntime\n"
            "from deeparche.orch.runtime import SessionRuntime\n")
        ok, probs = cd.check_examples_contract(root)
        assert ok, probs

        _mk(root, "examples/product/bad.py",
            "from deeparche.product.orch.assembly import AssemblyConfig\n")
        _mk(root, "examples/platform/bad2.py",
            "import deeparche.product.cli.main\n")
        ok2, probs2 = cd.check_examples_contract(root)
        assert not ok2 and sum(1 for p in probs2 if "示例契约面" in p) == 2, probs2

    # 仓库现状：examples 只允许公共面（product / product.api / 平台面）
    repo_root = Path(__file__).parent.parent
    ok3, probs3 = cd.check_examples_contract(repo_root)
    assert ok3, "示例现状应通过契约面守卫：\n" + "\n".join(probs3)
    print("✅ 示例契约面守卫（内部子系统检出 + 仓库现状通过）")


def test_purity_repo_current_state():
    """当前仓库真实状态：白名单与实测必须一致（ratchet 种子）。"""
    repo_root = Path(__file__).parent.parent  # code/deeparche
    wl = cd.load_purity_whitelist()
    ok, probs = cd.check_platform_purity(repo_root, wl)
    assert ok, "当前仓库应通过平台纯度守卫：\n" + "\n".join(probs)
    files = len(wl["deeparche_literals"])
    total = sum(int(v) for v in wl["deeparche_literals"].values())
    print(f"✅ 平台纯度：仓库现状通过（白名单 {files} 文件 / {total} 处"
          f"——2026-09-12 S3 已清空，边界达成）")


if __name__ == "__main__":
    setup_stdout()
    test_purity_guard_literals()
    test_purity_guard_product_import()
    test_purity_guard_product_subdomain()
    test_product_contract_guard()
    test_examples_contract_guard()
    test_purity_repo_current_state()
    print("平台纯度守卫测试全部通过 ✅")
