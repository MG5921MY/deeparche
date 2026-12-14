#!/usr/bin/env python3
"""E0b final CLI/渠道面对比工具（test-only，OUT-000647 / REPORT-000648）。

用途：迁移完成后显式比较 **final capture** 与 **current fixture**：

    python code/deeparche/tests/migration/compare_cli_surface.py \
        --final <final_capture_dir>

判据：
1. `--final` 与 current fixture 同输入时零差异 -> 通过；
2. 差异必须命中 `current_expected_changes.json` 中已批准的路径声明；
   未声明差异 -> 失败（不更新 current fixture，不 skip/xfail）；
3. current fixture 只读——本工具绝不写 current 目录。

`current_expected_changes.json` 的每条差异必须引用 DEC/任务；`reserved`
段说明 approval/channel 迁移影响未确定前不得预设路径。

本工具不进入默认 L1；只由迁移任务显式调用（capture 的 `--compare` 复用本模块）。
"""
from __future__ import annotations

import argparse
import fnmatch
import json
import sys
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve()
FIXTURE_DIR = HERE.parents[1] / "fixtures" / "cli_surface"
DEFAULT_EXPECTED = FIXTURE_DIR / "current_expected_changes.json"
JSON_FIXTURES = (
    "current_startup.json",
    "current_commands.json",
    "current_behaviors.json",
)
GOLDEN_FILE = "current_display_golden.txt"
FIXTURE_FILES = JSON_FIXTURES + (GOLDEN_FILE,)
IGNORED_TOP_LEVEL = frozenset({"_meta"})
SCHEMA = 1


class _Missing:
    def __repr__(self) -> str:
        return "<missing>"


MISSING = _Missing()


@dataclass(frozen=True)
class ChangeRule:
    """一条已批准差异的路径声明。"""

    change_id: str
    source: str
    task: str
    fixture: str
    pattern: str


@dataclass
class Diff:
    """current -> final 的一处差异；declared_by 非空表示已批准。"""

    fixture: str
    path: str
    kind: str
    current: Any
    final: Any
    declared_by: str | None = None


@dataclass
class Comparison:
    diffs: list[Diff] = field(default_factory=list)

    @property
    def declared(self) -> list[Diff]:
        return [diff for diff in self.diffs if diff.declared_by]

    @property
    def undeclared(self) -> list[Diff]:
        return [diff for diff in self.diffs if not diff.declared_by]


def _fail(message: str) -> None:
    raise ValueError(message)


def load_expected_changes(
        path: Path) -> tuple[dict, list[ChangeRule]]:
    """读取并校验 expected changes manifest；非法即 fail-visible。"""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        _fail(f"无法读取 expected_changes：{path}（{exc}）")
    except json.JSONDecodeError as exc:
        _fail(f"expected_changes 不是合法 JSON：{path}（{exc}）")
    if not isinstance(data, dict):
        _fail(f"expected_changes 顶层必须是对象：{path}")
    if data.get("schema") != SCHEMA:
        _fail(f"expected_changes schema 必须为 {SCHEMA}：{path}")
    meta = data.get("meta")
    if not isinstance(meta, dict) or not meta.get("task"):
        _fail("expected_changes 缺少 meta.task")
    reserved = data.get("reserved")
    if (not isinstance(reserved, dict)
            or not reserved.get("approval")
            or not reserved.get("channel")):
        _fail("expected_changes 缺少 reserved.approval / reserved.channel")
    changes = data.get("approved_changes")
    if not isinstance(changes, list) or not changes:
        _fail("expected_changes.approved_changes 必须是非空列表")
    rules: list[ChangeRule] = []
    seen: set[str] = set()
    for index, entry in enumerate(changes):
        if not isinstance(entry, dict):
            _fail(f"approved_changes[{index}] 必须是对象")
        change_id = entry.get("id")
        source = entry.get("source")
        task = entry.get("task")
        if not change_id or not isinstance(change_id, str):
            _fail(f"approved_changes[{index}] 缺少 id")
        if change_id in seen:
            _fail(f"approved_changes id 重复：{change_id}")
        seen.add(change_id)
        if not source or not isinstance(source, str):
            _fail(f"{change_id} 缺少 source（必须引用 DEC/任务）")
        if not task or not isinstance(task, str):
            _fail(f"{change_id} 缺少 task（必须引用落地任务）")
        paths = entry.get("fixture_paths")
        if not isinstance(paths, list) or not paths:
            _fail(f"{change_id} 缺少 fixture_paths")
        for ref in paths:
            if not isinstance(ref, str) or ":" not in ref:
                _fail(f"{change_id} 的 fixture_paths 必须是 "
                      f"'<fixture>:<path>'：{ref!r}")
            fixture, _, pattern = ref.partition(":")
            if fixture not in JSON_FIXTURES:
                _fail(f"{change_id} 引用了非 JSON fixture：{fixture!r}")
            if not pattern:
                _fail(f"{change_id} 的路径声明为空：{ref!r}")
            rules.append(ChangeRule(
                change_id=change_id, source=source, task=task,
                fixture=fixture, pattern=pattern))
    return data, rules


def _render_path(parts: list[Any]) -> str:
    out = ""
    for part in parts:
        if isinstance(part, int):
            out += f"[{part}]"
        else:
            out += ("." if out else "") + str(part)
    return out or "<root>"


def _collect_diffs(current: Any, final: Any, parts: list[Any],
                   fixture: str, out: list[Diff]) -> None:
    if type(current) is not type(final):
        out.append(Diff(fixture, _render_path(parts), "type", current, final))
        return
    if isinstance(current, dict):
        for key in sorted(set(current) | set(final)):
            if not parts and key in IGNORED_TOP_LEVEL:
                continue
            child = parts + [key]
            if key not in final:
                out.append(Diff(fixture, _render_path(child), "removed",
                                current[key], MISSING))
            elif key not in current:
                out.append(Diff(fixture, _render_path(child), "added",
                                MISSING, final[key]))
            else:
                _collect_diffs(current[key], final[key], child, fixture, out)
        return
    if isinstance(current, list):
        if len(current) != len(final):
            out.append(Diff(fixture, _render_path(parts), "length",
                            len(current), len(final)))
        shared = min(len(current), len(final))
        for index in range(shared):
            _collect_diffs(current[index], final[index], parts + [index],
                           fixture, out)
        for index in range(shared, len(current)):
            out.append(Diff(fixture, _render_path(parts + [index]), "removed",
                            current[index], MISSING))
        for index in range(shared, len(final)):
            out.append(Diff(fixture, _render_path(parts + [index]), "added",
                            MISSING, final[index]))
        return
    if current != final:
        out.append(Diff(fixture, _render_path(parts), "value",
                        current, final))


def _collect_golden_diffs(current_text: str, final_text: str,
                          out: list[Diff]) -> None:
    current_lines = current_text.splitlines()
    final_lines = final_text.splitlines()
    if len(current_lines) != len(final_lines):
        out.append(Diff(GOLDEN_FILE, "lines", "length",
                        len(current_lines), len(final_lines)))
    shared = min(len(current_lines), len(final_lines))
    for index in range(shared):
        if current_lines[index] != final_lines[index]:
            out.append(Diff(GOLDEN_FILE, f"line[{index}]", "value",
                            current_lines[index], final_lines[index]))


def _has_glob(pattern: str) -> bool:
    return any(char in pattern for char in "*?[")


def _is_descendant(path: str, prefix: str) -> bool:
    return path.startswith(prefix + ".") or path.startswith(prefix + "[")


def _assign_declarations(diffs: list[Diff],
                         rules: list[ChangeRule]) -> None:
    for diff in diffs:
        for rule in rules:
            if rule.fixture != diff.fixture:
                continue
            matched = fnmatch.fnmatchcase(diff.path, rule.pattern)
            if not matched and not _has_glob(rule.pattern):
                matched = _is_descendant(diff.path, rule.pattern)
            if matched:
                diff.declared_by = rule.change_id
                break


def _load_text(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8")
    except OSError as exc:
        _fail(f"无法读取 {path}（{exc}）")


def compare_dirs(current_dir: Path, final_dir: Path,
                 expected_path: Path | None = None) -> Comparison:
    """比较 current fixture 目录与 final capture 目录（只读，不写 current）。"""
    expected_path = Path(expected_path) if expected_path else DEFAULT_EXPECTED
    _, rules = load_expected_changes(expected_path)
    diffs: list[Diff] = []
    for fixture in JSON_FIXTURES:
        current_path = Path(current_dir) / fixture
        final_path = Path(final_dir) / fixture
        for path in (current_path, final_path):
            if not path.is_file():
                _fail(f"缺少 fixture：{path}")
        current_text = _load_text(current_path)
        final_text = _load_text(final_path)
        try:
            current_data = json.loads(current_text)
            final_data = json.loads(final_text)
        except json.JSONDecodeError as exc:
            _fail(f"fixture 不是合法 JSON：{exc}")
        _collect_diffs(current_data, final_data, [], fixture, diffs)
    current_golden = Path(current_dir) / GOLDEN_FILE
    final_golden = Path(final_dir) / GOLDEN_FILE
    for path in (current_golden, final_golden):
        if not path.is_file():
            _fail(f"缺少 fixture：{path}")
    _collect_golden_diffs(
        _load_text(current_golden), _load_text(final_golden), diffs)
    _assign_declarations(diffs, rules)
    return Comparison(diffs=diffs)


def _short(value: Any, limit: int = 160) -> str:
    text = repr(value)
    if len(text) <= limit:
        return text
    return text[:limit - 3] + "..."


def _print_diff(prefix: str, diff: Diff) -> None:
    print(f"  {prefix} {diff.fixture}:{diff.path} ({diff.kind}) "
          f"{_short(diff.current)} -> {_short(diff.final)}")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="final CLI/渠道面 vs current fixture + expected changes")
    parser.add_argument("--current", default=str(FIXTURE_DIR),
                        help="current fixture 目录（只读）")
    parser.add_argument("--final", required=True,
                        help="final capture 目录（capture_current_cli.py 输出）")
    parser.add_argument("--expected", default=str(DEFAULT_EXPECTED),
                        help="已批准差异 manifest")
    args = parser.parse_args(argv)
    try:
        result = compare_dirs(
            Path(args.current), Path(args.final), Path(args.expected))
    except ValueError as exc:
        print(f"❌ final 对比失败：{exc}", file=sys.stderr)
        return 2
    print(f"final:    {args.final}")
    print(f"current:  {args.current}")
    print(f"expected: {args.expected}")
    print(f"差异：{len(result.diffs)} 条"
          f"（已声明 {len(result.declared)} / 未声明 {len(result.undeclared)}）")
    for diff in result.declared:
        _print_diff(f"[已声明 {diff.declared_by}]", diff)
    if result.undeclared:
        for diff in result.undeclared:
            _print_diff("❌ [未声明]", diff)
        print("❌ final 与 current 存在未声明差异；"
              "current fixture 不得为此更新。", file=sys.stderr)
        return 1
    if not result.diffs:
        print("✅ final 与 current 零差异。")
    else:
        print("✅ final 与 current 差异均在 current_expected_changes.json "
              "声明范围内。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
