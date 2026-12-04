#!/usr/bin/env python3
"""文档漂移守卫的 public/私有双模自测（2026-11-16 · OUT-000293）。

覆盖：
1. 默认模式：真实私有树 gate0 + 公共检查全绿；
2. `--public`：无 `.tasks` 的合成根仍绿，且打印精确 SKIP（不把私有 gate
   伪装为 passed；`check_problem_task_map` 不得被调用）；
3. 默认模式：合成根有 `.tasks` 但缺 `PROBLEM_TASK_MAP.md` ⇒ 仍红
   （public 模式不得改变默认行为）；
4. `--public`：公共检查仍可独立失败（SKIP 不吞红）。

运行：python tests/test_doc_drift_guard.py
"""

import contextlib
import importlib.util
import io
import os
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import scratch_path, setup_stdout  # noqa: E402

_GUARD = code_dir / "deeparche" / "scripts" / "check_doc_drift.py"
_PUBLIC_SKIP = "SKIP: gate0 需要私有 .tasks/PROBLEM_TASK_MAP.md（public 模式）"


def _load_guard():
    spec = importlib.util.spec_from_file_location("_chk_doc_drift", _GUARD)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _run_main(mod, argv: list[str], repo_root: Path | None = None):
    """跑守卫入口并捕获输出；repo_root 经 DACH_REPO_ROOT 注入（用后恢复）。"""
    out = io.StringIO()
    saved = os.environ.get("DACH_REPO_ROOT")
    if repo_root is not None:
        os.environ["DACH_REPO_ROOT"] = str(repo_root)
    try:
        with contextlib.redirect_stdout(out):
            rc = mod.main(argv)
    finally:
        if saved is None:
            os.environ.pop("DACH_REPO_ROOT", None)
        else:
            os.environ["DACH_REPO_ROOT"] = saved
    return rc, out.getvalue()


def test_real_tree_default_green():
    """默认模式：真实树 gate0（私有 .tasks）与公共检查全绿。

    公开树（无 `.tasks/PROBLEM_TASK_MAP.md`）走**显式 public 分支**：仍要求
    公共检查全绿并打印精确 SKIP；私有树继续执行完整默认断言（不弱化）。
    """
    mod = _load_guard()
    repo = mod._resolve_repo()
    map_path = (repo / ".tasks" / "PROBLEM_TASK_MAP.md") if repo is not None else None
    if map_path is not None and map_path.is_file():
        rc, text = _run_main(mod, [])
        assert rc == 0, f"真实私有树默认模式应绿（返回 {rc}）：{text[-2000:]}"
        assert "PROBLEM_TASK_MAP 全部问题项" in text, text
        assert "全部通过" in text, text
        print("✅ 默认模式：真实树 gate0 + 公共检查全绿")
        return
    rc, text = _run_main(mod, ["--public"], repo_root=repo)
    assert rc == 0, f"公开树（无 .tasks）应绿（返回 {rc}）：{text[-2000:]}"
    assert _PUBLIC_SKIP in text, text
    assert "公共检查全部通过" in text, text
    print("✅ 公开树：无私有映射表 ⇒ 显式 --public（gate0 SKIP，公共检查全绿）")


def test_public_mode_skips_gate0_without_private_tasks():
    """--public：无 `.tasks` 的合成根绿，打印精确 SKIP，且不调用私有 gate0。"""
    mod = _load_guard()
    root = Path(scratch_path("doc_drift_public_"))       # 无 .tasks 的合成根

    def _forbidden_gate0():
        raise AssertionError("--public 不得调用依赖 .tasks 的 gate0")

    mod.check_problem_task_map = _forbidden_gate0
    rc, text = _run_main(mod, ["--public"], repo_root=root)
    assert rc == 0, f"--public 应绿（返回 {rc}）：{text[-2000:]}"
    assert _PUBLIC_SKIP in text, text
    assert "公共检查全部通过" in text, text
    assert "gate0 SKIP——未计入通过" in text, text
    assert "全部通过 ✅（4/4" not in text, text
    print("✅ --public：合成根无 .tasks 仍绿；gate0 精确 SKIP（未计入通过）")


def test_default_mode_still_requires_private_map():
    """默认模式：有 `.tasks` 但缺 PROBLEM_TASK_MAP.md ⇒ 仍红（不静默跳过）。"""
    mod = _load_guard()
    root = Path(scratch_path("doc_drift_default_"))
    (root / ".tasks").mkdir()

    rc, text = _run_main(mod, [], repo_root=root)
    assert rc == 1, f"缺私有映射表时默认模式应红（返回 {rc}）：{text[-2000:]}"
    assert "PROBLEM_TASK_MAP.md 不存在" in text, text
    assert "1/4 类断言失败" in text, text
    print("✅ 默认模式：缺私有映射表仍红（public 未改变默认行为）")


def test_public_mode_does_not_swallow_public_failure():
    """--public：公共检查失败仍独立报红（SKIP 不等于全绿）。"""
    mod = _load_guard()
    mod.check_error_code_count = lambda: True
    mod.check_command_count = lambda: True
    mod.check_orch_membership = lambda: False

    rc, text = _run_main(mod, ["--public"])
    assert rc == 1, f"公共检查失败时 --public 应红（返回 {rc}）：{text[-2000:]}"
    assert _PUBLIC_SKIP in text, text
    assert "1/3 类断言失败" in text, text
    print("✅ --public：公共检查失败仍独立报红（SKIP 不吞红）")


TESTS = [test_real_tree_default_green,
         test_public_mode_skips_gate0_without_private_tasks,
         test_default_mode_still_requires_private_map,
         test_public_mode_does_not_swallow_public_failure]


def main() -> int:
    setup_stdout()
    failures = []
    for test in TESTS:
        try:
            test()
        except Exception as exc:  # noqa: BLE001
            failures.append(test.__name__)
            print(f"❌ {test.__name__}: {type(exc).__name__}: {exc}")
    if failures:
        print(f"\n文档漂移守卫自测失败 {len(failures)}/{len(TESTS)} ❌：{failures}")
        return 1
    print(f"\n文档漂移守卫自测全部通过 ✅（{len(TESTS)} 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
