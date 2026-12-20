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
    """产品子域方向：orch/api + process/channels/host 低层边界（E6）。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _mk(root, "product/orch/a.py",
            "from deeparche.product.api.commands import x\n")
        _mk(root, "product/api/b.py",
            "from deeparche.product.cli.main import y\n")
        _mk(root, "product/process/c.py",
            "from deeparche.product.cli.main import z\n")
        _mk(root, "product/channels/d.py",
            "from deeparche.product.api.runtime import ProductRuntime\n")
        _mk(root, "product/host/e.py",
            "from deeparche.product.harness import HarnessService\n")
        _mk(root, "product/host/f.py",
            "from deeparche.product.api import ProductRuntime\n")
        _mk(root, "product/cli/g.py", "z = 3\n")  # 终端层无限制

        ok, probs = cd.check_platform_purity(root, _EMPTY_WL)
        assert not ok, probs
        assert sum(1 for p in probs if "产品子域方向" in p) == 5, probs
        assert any("channels 守卫" in p for p in probs), probs
        assert any("host 低层守卫" in p for p in probs), probs
    print("✅ 平台纯度：产品子域方向检出（orch/api + process/channels/host）")


def test_product_layer_boundaries_repo_state():
    """仓库现状：process↛cli/host；channels↛api/ProductRuntime；host 只低层。"""
    product = Path(__file__).parent.parent / "product"

    for path in sorted((product / "process").rglob("*.py")):
        for module in cd._ast_product_imports(
                path.read_text(encoding="utf-8")):
            assert not module.startswith(("deeparche.product.cli",
                                          "deeparche.product.host")), (
                f"{path} process 不得 import {module}")

    for path in sorted((product / "channels").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert not cd._ast_references_name(text, "ProductRuntime"), (
            f"{path} channels 不得引用 ProductRuntime")
        for module in cd._ast_product_imports(text):
            assert not module.startswith("deeparche.product.api"), (
                f"{path} channels 不得 import {module}（只经 harness）")

    for path in sorted((product / "host").rglob("*.py")):
        text = path.read_text(encoding="utf-8")
        assert not cd._ast_references_name(text, "ProductRuntime"), (
            f"{path} host 不得引用 ProductRuntime")
        for module in cd._ast_product_imports(text):
            assert module.startswith(("deeparche.product.api",
                                      "deeparche.product.host")), (
                f"{path} host 只允许低层 product.api，实际 import {module}")
            assert not module.startswith(("deeparche.product.api.runtime",
                                          "deeparche.product.api.commands")), (
                f"{path} host 不得 import {module}（只允许 api.display/owner）")
    print("✅ 仓库现状：process/channels/host 产品子域边界（E6）")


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


def test_base_zero_step_cost_product_pollution():
    """底座 0 污染：step 成本产品语义只在 product/orch/cost_view.py。

    - llm/pricing.py：只保留通用计费原语；不得引用 `sys_turn_meta` /
      `StepCostView` / `STEP_STATE_` / 产品层。
    - core/loop.py：`step_ready` 只发通用引用/usage；不得导入产品层或
      llm.pricing，不得出现 `.deeparche`。
    - orch/service：展示转换；不得导入产品层，不得承载 step 成本产品状态。
    - product/orch/cost_view.py：承接产品 step 视图与 `sys_turn_meta` 状态；
      ProductRuntime.cost_steps 从该模块接线。
    """
    pkg = Path(__file__).parent.parent

    pricing = (pkg / "llm" / "pricing.py").read_text(encoding="utf-8")
    for token in ("sys_turn_meta", "StepCost", "STEP_STATE_",
                  "build_step_cost_view", "deeparche.product", "product"):
        assert token not in pricing, f"llm/pricing.py 不得含 {token!r}"
    for token in ("class CostEntry", "class TurnCost",
                  "class PricingSnapshot", "def cost_of",
                  "from deeparche.core.types import CacheStats, Usage"):
        assert token in pricing, f"llm/pricing.py 缺少通用原语 {token!r}"

    loop = (pkg / "core" / "loop.py").read_text(encoding="utf-8")
    assert not cd._ast_product_imports(loop), "core/loop.py 不得导入产品层"
    for token in ("deeparche.product", "deeparche.llm.pricing",
                  ".deeparche", "StepCostView", "build_step_cost_view",
                  "sys_turn_meta"):
        assert token not in loop, f"core/loop.py 不得含 {token!r}"

    for name in ("events.py", "stream.py"):
        text = (pkg / "orch" / "service" / name).read_text(encoding="utf-8")
        assert not cd._ast_product_imports(text), (
            f"orch/service/{name} 不得导入产品层")
        for token in ("StepCostView", "build_step_cost_view", "STEP_STATE_",
                      "sys_turn_meta", "cost.steps", ".deeparche"):
            assert token not in text, f"orch/service/{name} 不得含 {token!r}"

    cost_view = (pkg / "product" / "orch" / "cost_view.py").read_text(
        encoding="utf-8")
    for token in ("class StepCost", "class StepCostView",
                  "def build_step_cost_view", "def _collect_step_turns",
                  "sys_turn_meta", "next_before_step_id"):
        assert token in cost_view, (
            f"product/orch/cost_view.py 缺少产品视图职责 {token!r}")

    runtime = (pkg / "product" / "api" / "runtime.py").read_text(
        encoding="utf-8")
    assert ("from deeparche.product.orch.cost_view import "
            "build_step_cost_view") in runtime, (
        "ProductRuntime.cost_steps 必须从 product/orch/cost_view 接线")
    print("✅ 底座 0 污染：llm 通用计费 / core 通用 step_ready / "
          "orch 展示无产品成本 / product 承接 StepCostView")


def test_product_contract_protocols_and_storage_symbols():
    """protocols 正则覆盖 + 公开存储符号契约（负向/正向；PLAN-000453 P3）。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _mk(root, "product/api/ok.py",
            "import deeparche\n"
            "from deeparche import __version__\n"
            "from deeparche.protocols.decision import DecisionClient\n"
            "from deeparche.protocols.vector import EmbeddingClient\n"
            "from deeparche.orch.session import (\n"
            "    SessionMetaWrite, EventTransform, derive_session_identity)\n"
            "from deeparche.orch.sqlite_session import SqliteSessionStore\n"
            "from deeparche.orch.session_lock import SessionBusy\n")
        ok, probs = cd.check_product_contract(root)
        assert ok, probs
        private_ok, private_probs = cd.check_product_private_symbols(root)
        assert private_ok, private_probs

        _mk(root, "product/api/bad_protocols.py",
            "from deeparche.protocols.unknown import Thing\n")
        ok2, probs2 = cd.check_product_contract(root)
        assert not ok2 and any(
            "deeparche.protocols.unknown" in p for p in probs2), probs2

        _mk(root, "product/api/bad_private.py",
            "from deeparche.orch.session import "
            "_session_identity_from_index\n")
        ok3, probs3 = cd.check_product_private_symbols(root)
        assert not ok3 and any(
            "_session_identity_from_index" in p for p in probs3), probs3

        _mk(root, "product/api/bad_symbol.py",
            "from deeparche.orch.sqlite_session import DB_SCHEMA_VERSION\n")
        ok4, probs4 = cd.check_product_contract(root)
        assert not ok4 and any(
            "DB_SCHEMA_VERSION" in p for p in probs4), probs4

        _mk(root, "product/api/bad_top.py",
            "from deeparche import _private_symbol\n")
        ok5, probs5 = cd.check_product_contract(root)
        assert not ok5 and any("顶层符号" in p for p in probs5), probs5
    print("✅ 产品契约面：protocols/公开存储符号/私有符号/顶层符号（正负向）")


def test_product_storage_guard_negative_and_positive():
    """product 直接物理存储：sqlite3/PRAGMA/会话表/File staging 直写 fail；
    旧 0.50.10 File 只读解析不误伤。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _mk(root, "product/orch/legacy_read.py",
            "from pathlib import Path\n"
            "def read_legacy(directory):\n"
            "    index = Path(directory) / 'session.json'\n"
            "    events = Path(directory) / 'events.jsonl'\n"
            "    return index.open('rb').read(), events.open('rb').read()\n")
        ok, probs = cd.check_product_storage_guard(root)
        assert ok, probs

        _mk(root, "product/orch/bad_sqlite.py",
            "import sqlite3\n")
        _mk(root, "product/orch/bad_pragma.py",
            "def f(conn):\n    conn.execute('PRAGMA user_version')\n")
        _mk(root, "product/orch/bad_sql.py",
            "SQL = 'DELETE FROM session_meta'\n")
        _mk(root, "product/orch/bad_db.py",
            "def f(staged):\n"
            "    db = staged / 'session.db'\n"
            "    return open(db, 'wb')\n")
        _mk(root, "product/orch/bad_events.py",
            "def f(staged):\n"
            "    events = staged / 'events.jsonl'\n"
            "    with events.open('a', encoding='utf-8') as fh:\n"
            "        fh.write('x')\n")
        ok2, probs2 = cd.check_product_storage_guard(root)
        assert not ok2, probs2
        for name in ("bad_sqlite.py", "bad_pragma.py", "bad_sql.py",
                     "bad_db.py", "bad_events.py"):
            assert any(name in p for p in probs2), (name, probs2)
    print("✅ 产品物理存储守卫：sqlite3/PRAGMA/表 SQL/File 直写 fail；旧读解析 pass")


def test_purity_whitelist_empty_guard():
    """purity_whitelist 必须为空（不得用白名单掩盖边界违规）。"""
    ok, probs = cd.check_purity_whitelist_empty()
    assert ok, probs
    bad = {"deeparche_literals": {"orch/a.py": 1},
           "platform_imports_product": {}}
    ok2, probs2 = cd.check_purity_whitelist_empty(bad)
    assert not ok2 and any("纯度白名单非空" in p for p in probs2), probs2
    print("✅ 纯度白名单：空表通过；非空 fail")


def test_product_import_inventory_soft_ratchet():
    """253/151 口径 inventory：未锁模块新公开符号只入 inventory，不硬阻断。"""
    with tempfile.TemporaryDirectory() as td:
        root = Path(td)
        _mk(root, "product/api/a.py",
            "from deeparche.orch.transcript import DisplayProjector\n"
            "from deeparche.orch.providers import load_providers\n"
            "from deeparche.orch.providers import a_brand_new_public_symbol\n")
        ok, probs = cd.check_product_contract(root)
        assert ok, probs        # 未锁模块：soft inventory，不做全量硬白名单
        inventory = cd.product_platform_import_inventory(root)
        assert inventory["product_files"] == 1, inventory
        assert inventory["import_pairs"] == 3, inventory
        assert inventory["platform_modules"] == 2, inventory
        assert inventory["categories"].get("orch") == 3, inventory
    repo_root = Path(__file__).parent.parent
    repo_inventory = cd.product_platform_import_inventory(repo_root)
    assert repo_inventory["import_pairs"] >= 240, repo_inventory
    assert repo_inventory["private_symbols"] == 0, repo_inventory
    print(f"✅ product→platform inventory（soft）：{repo_inventory['import_pairs']} "
          f"pairs / {repo_inventory['platform_modules']} modules / "
          f"{repo_inventory['private_symbols']} private")


def test_storage_symbol_contracts_registered():
    """公开存储符号契约必须与平台模块真实属性一致（防登记漂移）。"""
    import importlib
    for module, symbols in cd.PRODUCT_PLATFORM_SYMBOL_CONTRACTS.items():
        mod = importlib.import_module(module)
        missing = sorted(name for name in symbols if not hasattr(mod, name))
        assert not missing, (module, missing)
    print("✅ 公开存储符号契约与平台模块一致")


def test_boundary_guards_repo_state():
    """仓库现状：产品契约/私有符号/物理存储/白名单守卫全部通过。"""
    repo_root = Path(__file__).parent.parent
    for label, check in (
            ("产品契约面", lambda: cd.check_product_contract(repo_root)),
            ("产品私有符号", lambda: cd.check_product_private_symbols(repo_root)),
            ("产品物理存储", lambda: cd.check_product_storage_guard(repo_root)),
            ("纯度白名单", cd.check_purity_whitelist_empty)):
        ok, probs = check()
        assert ok, f"{label} 未通过：\n" + "\n".join(probs)
    print("✅ 仓库现状：产品边界守卫全绿")


if __name__ == "__main__":
    setup_stdout()
    test_purity_guard_literals()
    test_purity_guard_product_import()
    test_purity_guard_product_subdomain()
    test_product_layer_boundaries_repo_state()
    test_product_contract_guard()
    test_examples_contract_guard()
    test_purity_repo_current_state()
    test_base_zero_step_cost_product_pollution()
    test_product_contract_protocols_and_storage_symbols()
    test_product_storage_guard_negative_and_positive()
    test_purity_whitelist_empty_guard()
    test_product_import_inventory_soft_ratchet()
    test_storage_symbol_contracts_registered()
    test_boundary_guards_repo_state()
    print("平台纯度守卫测试全部通过 ✅")
