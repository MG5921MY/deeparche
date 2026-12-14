#!/usr/bin/env python3
"""R1 CLI parity 独立 runner（非默认 L1）。

未修复代码上必须为红：运行 `python code/deeparche/tests/migration/run_cli_parity.py`
逐项打印 PASS/FAIL，任一 FAIL ⇒ 退出码 1。

`--json` 输出机器可读结果（`-` = stdout）；`--emit-baseline` 输出由当前
FAIL case 组成、可直接落盘的 gap 账本（`-` = stdout）。
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
CODE_DIR = HERE.parents[3]
if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))
if str(HERE.parent) not in sys.path:
    sys.path.insert(0, str(HERE.parent))

import cli_parity_cases as cases  # noqa: E402


def _short(value: object, limit: int = 220) -> str:
    text = json.dumps(value, ensure_ascii=False, default=str, sort_keys=True)
    if len(text) <= limit:
        return text
    return text[: limit - 3] + "..."


def _baseline_payload(results: list[cases.CaseResult]) -> dict:
    gaps = []
    for result in results:
        if result.passed:
            continue
        gaps.append({
            "id": result.id,
            "category": result.category,
            "expected": result.expected,
            "current": result.current,
            "evidence": list(result.evidence),
            "status": "gap",
            "report": result.report,
        })
    return {
        "schema": 1,
        "source": (
            ".reviewer/REPORTS/REPORT-000627-cli-parity-audit-consolidated.md"
            " + .reviewer/PLANS/PLAN-000409-cli-contract-recovery-execution.md §4"
        ),
        "fixtures": "code/deeparche/tests/fixtures/legacy_cli",
        "gaps": gaps,
    }


def _write_or_print(payload: dict, target: str) -> None:
    text = json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
    if target == "-":
        sys.stdout.write(text)
        return
    Path(target).write_text(text, encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="R1 CLI parity runner")
    parser.add_argument("--json", nargs="?", const="-", default=None,
                        metavar="PATH", help="输出 JSON 结果（- = stdout）")
    parser.add_argument("--emit-baseline", nargs="?", const="-", default=None,
                        metavar="PATH", help="输出 gap baseline JSON（- = stdout）")
    parser.add_argument("--only", action="append", default=[],
                        metavar="ID", help="只运行指定 case（可重复）")
    args = parser.parse_args(argv)

    selected = list(cases.CASES)
    if args.only:
        wanted = set(args.only)
        selected = [case for case in selected if case.id in wanted]
        unknown = wanted - {case.id for case in selected}
        if unknown:
            print(f"未知 case: {', '.join(sorted(unknown))}", file=sys.stderr)
            return 2

    results: list[cases.CaseResult] = []
    for case in selected:
        try:
            result = cases.run_case(case)
        except BaseException as exc:  # noqa: BLE001
            result = cases.CaseResult(
                id=case.id, category=case.category, title=case.title,
                expected=case.expected,
                current={"probe_error": f"{type(exc).__name__}: {exc}"},
                passed=False, evidence=case.evidence, report=case.report)
        results.append(result)
        status = "PASS" if result.passed else "FAIL"
        print(f"[{status}] {result.id}  {result.title}")
        if not result.passed:
            print(f"        expected: {_short(result.expected)}")
            print(f"        current : {_short(result.current)}")

    failed = [result for result in results if not result.passed]
    print(f"\nR1 parity: {len(results) - len(failed)}/{len(results)} PASS, "
          f"{len(failed)} FAIL")

    if args.json is not None:
        payload = {
            "schema": 1,
            "total": len(results),
            "failed": len(failed),
            "cases": [
                {
                    "id": result.id,
                    "category": result.category,
                    "title": result.title,
                    "expected": result.expected,
                    "current": result.current,
                    "passed": result.passed,
                    "evidence": list(result.evidence),
                    "report": result.report,
                }
                for result in results
            ],
        }
        _write_or_print(payload, args.json)
    if args.emit_baseline is not None:
        _write_or_print(_baseline_payload(results), args.emit_baseline)

    return 0 if not failed else 1


if __name__ == "__main__":
    raise SystemExit(main())
