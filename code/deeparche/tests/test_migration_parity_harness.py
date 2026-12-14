#!/usr/bin/env python3
"""R1 parity baseline 结构守卫（默认 L1：只校验 schema/ID/字段，不执行 case）。

未修复 parity case 由 `tests/migration/run_cli_parity.py` 独立执行；
本文件只保证：
1. `parity_baseline.json` schema/字段/证据格式完整；
2. baseline 的 id/category/expected/evidence 与 `cli_parity_cases.CASES` 一致；
3. case 注册表 stable id 唯一且字段完整。

运行：python tests/test_migration_parity_harness.py
"""

import importlib.util
import json
import os
import re
import sys
from pathlib import Path

code_dir = os.path.dirname(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

TESTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = TESTS_DIR.parents[2]
CASES_PATH = TESTS_DIR / "migration" / "cli_parity_cases.py"
BASELINE_PATH = TESTS_DIR / "fixtures" / "legacy_cli" / "parity_baseline.json"

_ID_RE = re.compile(r"^[a-z][a-z0-9_]*(?:\.[a-z0-9_]+)+$")
_EVIDENCE_RE = re.compile(
    r"^(?:[\w./-]+:\d+(?:-\d+)?|[\w./-]+#[\w./\[\]-]+)$")
_GAP_FIELDS = ("id", "category", "expected", "current", "evidence",
               "status", "report")
_CASE_FIELDS = ("id", "category", "title", "expected", "probe",
                "evidence", "report")


def _load_cases():
    spec = importlib.util.spec_from_file_location(
        "cli_parity_cases_l1", CASES_PATH)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _load_baseline() -> dict:
    return json.loads(BASELINE_PATH.read_text(encoding="utf-8"))


def _evidence_target(entry: str) -> str:
    return entry.split("#", 1)[0].rsplit(":", 1)[0]


def _evidence_exists(target: str) -> bool:
    if (REPO_ROOT / target).is_file():
        return True
    if target.startswith("code/"):
        code_root = TESTS_DIR.parents[1]
        return (code_root / target[len("code/"):]).is_file()
    return False


def test_baseline_schema() -> None:
    data = _load_baseline()
    assert isinstance(data, dict), type(data)
    assert data.get("schema") == 1, data.get("schema")
    assert isinstance(data.get("source"), str) and data["source"], data
    assert isinstance(data.get("fixtures"), str) and data["fixtures"], data
    gaps = data.get("gaps")
    # 0 gap 是修复完成后的合法状态（R4 2026-12-08：21/21 PASS ⇒ baseline 清空）；
    # schema 只要求该字段是列表（逐条 gap 的字段/证据仍由下一用例校验）。
    assert isinstance(gaps, list), data
    print(f"✅ baseline schema 完整（{len(gaps)} gaps）")


def test_gap_fields_and_evidence() -> None:
    gaps = _load_baseline()["gaps"]
    seen: set[str] = set()
    for gap in gaps:
        assert isinstance(gap, dict), gap
        for name in _GAP_FIELDS:
            assert name in gap, (gap.get("id"), name)
        gap_id = gap["id"]
        assert isinstance(gap_id, str) and _ID_RE.match(gap_id), gap_id
        assert gap_id not in seen, f"duplicate gap id: {gap_id}"
        seen.add(gap_id)
        assert gap["status"] == "gap", gap
        assert isinstance(gap["category"], str) and gap["category"], gap
        assert isinstance(gap["report"], str) and gap["report"], gap
        evidence = gap["evidence"]
        assert isinstance(evidence, list) and evidence, gap_id
        for entry in evidence:
            assert isinstance(entry, str) and _EVIDENCE_RE.match(entry), \
                (gap_id, entry)
            target = _evidence_target(entry)
            assert _evidence_exists(target), (gap_id, target)
        json.dumps(gap["expected"], ensure_ascii=False)
        json.dumps(gap["current"], ensure_ascii=False)
        assert gap["expected"] != gap["current"], gap_id
    print(f"✅ gap 字段/证据格式完整（{len(gaps)} gaps）")


def test_case_registry_integrity() -> None:
    cases = _load_cases()
    registry = cases.CASES
    assert isinstance(registry, tuple) and registry, type(registry)
    seen: set[str] = set()
    for case in registry:
        for name in _CASE_FIELDS:
            assert hasattr(case, name), (case, name)
        case_id = case.id
        assert isinstance(case_id, str) and _ID_RE.match(case_id), case_id
        assert case_id not in seen, f"duplicate case id: {case_id}"
        seen.add(case_id)
        assert callable(case.probe), case_id
        assert isinstance(case.expected, (str, int, float, bool, list, dict,
                                          tuple, type(None))), case_id
        assert case.evidence, case_id
        for entry in case.evidence:
            assert isinstance(entry, str) and _EVIDENCE_RE.match(entry), \
                (case_id, entry)
    print(f"✅ case 注册表完整（{len(registry)} cases）")


def test_baseline_matches_case_registry() -> None:
    cases = {case.id: case for case in _load_cases().CASES}
    gaps = _load_baseline()["gaps"]
    assert len(gaps) <= len(cases), (len(gaps), len(cases))
    for gap in gaps:
        case = cases.get(gap["id"])
        assert case is not None, f"baseline gap 不在 case 注册表: {gap['id']}"
        assert gap["category"] == case.category, gap["id"]
        assert gap["report"] == case.report, gap["id"]
        assert gap["expected"] == case.expected, gap["id"]
        assert list(gap["evidence"]) == list(case.evidence), gap["id"]
    print(f"✅ baseline 与 case 注册表一致（{len(gaps)} gaps）")


def main() -> None:
    setup_stdout()
    tests = [
        test_baseline_schema,
        test_gap_fields_and_evidence,
        test_case_registry_integrity,
        test_baseline_matches_case_registry,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nR1 parity harness 校验失败 ❌（"
              f"{len(tests) - failed}/{len(tests)} 通过）")
        sys.exit(1)
    print(f"\nR1 parity harness 校验全部通过 ✅（{len(tests)} 项）")


if __name__ == "__main__":
    main()
