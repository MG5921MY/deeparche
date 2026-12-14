#!/usr/bin/env python3
"""E0b 当前 CLI 面冻结采集工具（只读当前树，不改产品代码）。

用法（仓库根）：

    # 一次性采集并写 fixture（显式运行；默认 L1 不调用本工具）
    python code/deeparche/tests/migration/capture_current_cli.py

    # 显式比较：采集到临时目录，与 current fixture + expected changes 比较，
    # 不写 fixture；同输入零差异通过，未声明差异失败
    python code/deeparche/tests/migration/capture_current_cli.py --compare

默认跑两遍独立采集并比较归一化结果，一致后写入
`code/deeparche/tests/fixtures/cli_surface/`。采集失败/两次不一致时
失败退出，不写 fixture、不猜测。

约束：
- 只启动当前树 `code/`，不读取 `.tmp/legacy-cli`；
- 子进程隔离 HOME/TEMP，不触网（探针注入 fake adapter）；
- current fixture 是迁移后“不回归”的最终判据，不得为了迁移通过而修改；
- `--compare` 复用 `compare_cli_surface.py`，只读 current。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[4]
CODE_DIR = HERE.parents[3]
TESTS_DIR = HERE.parents[1]
FIXTURES_DIR = TESTS_DIR / "fixtures" / "cli_surface"
SUPPORT_PROBE = TESTS_DIR / "support" / "current_cli_probe.py"

if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

from deeparche.core.environment import NO_WINDOW_FLAGS  # noqa: E402

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_ISO_TS = re.compile(
    r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b")
_LOCAL_TS = re.compile(r"\b\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\b")
_ELAPSED = re.compile(r"\b\d+(?:\.\d+)?s\b")
_EVENT_ID = re.compile(r"\bevt-\d+-[0-9a-f]{8,}\b")
_LEASE_ID = re.compile(r"\blease-[0-9a-f]{8,}\b")
_TOK_S = re.compile(r"(?: · )?\b\d+(?:\.\d+)? tok/s\b")
_GENERATION_LINE = re.compile(r"(?m)^(\s*生成表现\s+).*$")
_VOLATILE_KEYS = frozenset({
    "captured_at", "created_at", "updated_at", "bound_at", "last_active",
    "started_at", "finished_at", "forked_at",
})


def _normalize_value(value, tokens, session_ids, attachment_ids):
    if isinstance(value, dict):
        out = {}
        for key, item in sorted(value.items()):
            if str(key) in _VOLATILE_KEYS and item not in (None, "", 0, 0.0):
                out[key] = "<TS>"
            else:
                out[key] = _normalize_value(item, tokens, session_ids,
                                            attachment_ids)
        return out
    if isinstance(value, list):
        return [_normalize_value(item, tokens, session_ids, attachment_ids)
                for item in value]
    if isinstance(value, str):
        text = _ANSI.sub("", value)
        for raw, token in tokens:
            if not raw:
                continue
            text = text.replace(raw, token)
            text = text.replace(raw.replace("\\", "/"), token)
            text = text.replace(raw.replace("/", "\\"), token)
        for session_id in session_ids:
            if session_id:
                text = text.replace(session_id, "<SESSION_ID>")
        for attachment_id in attachment_ids:
            if attachment_id:
                text = text.replace(attachment_id, "<ATTACHMENT_ID>")
        text = _ISO_TS.sub("<TS>", text)
        text = _LOCAL_TS.sub("<TS>", text)
        text = _ELAPSED.sub("<ELAPSED>", text)
        text = _GENERATION_LINE.sub(r"\1<GENERATION>", text)
        text = _EVENT_ID.sub("<EVENT_ID>", text)
        text = _LEASE_ID.sub("<LEASE_ID>", text)
        text = _TOK_S.sub("", text)
        return text
    return value


def _token_pairs(run_dir: Path, code_dir: Path) -> list[tuple[str, str]]:
    pairs = [
        (str(run_dir / "work_runtime"), "<WORK_RUNTIME>"),
        (str(run_dir / "work"), "<WORKDIR>"),
        (str(run_dir / "home"), "<HOME>"),
        (str(run_dir / "tmp"), "<TMP>"),
        (str(run_dir.parent), "<SCRATCH_ROOT>"),
        (str(run_dir), "<SCRATCH>"),
        (str(code_dir), "<CODE>"),
        (str(code_dir.parent), "<REPO>"),
        (run_dir.name, "<SCRATCH_NAME>"),
        (run_dir.parent.name, "<SCRATCH_ROOT_NAME>"),
    ]
    return sorted(pairs, key=lambda pair: len(pair[0]), reverse=True)


def _run_probe(code_dir: Path, repo_root: Path) -> dict:
    from deeparche.tests._test_bootstrap import scratch_path

    run_dir = Path(scratch_path("current_cli_capture_"))
    for name in ("work", "work_runtime", "home", "tmp"):
        (run_dir / name).mkdir(parents=True, exist_ok=True)
    out_path = run_dir / "capture.json"
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.update({
        "PYTHONPATH": str(code_dir),
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "DACH_ALLOW_NEWER_PY": "1",
        "DACH_REPO_ROOT": str(repo_root),
        "CURRENT_FAKE_KEY": "k",
        "HOME": str(run_dir / "home"),
        "USERPROFILE": str(run_dir / "home"),
        "APPDATA": str(run_dir / "home"),
        "TEMP": str(run_dir / "tmp"),
        "TMP": str(run_dir / "tmp"),
        "TMPDIR": str(run_dir / "tmp"),
    })
    proc = subprocess.run(
        [sys.executable, str(SUPPORT_PROBE),
         "--work-root", str(run_dir),
         "--out", str(out_path),
         "--repo-root", str(repo_root)],
        cwd=str(run_dir), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=900,
        creationflags=NO_WINDOW_FLAGS,
    )
    if proc.returncode != 0 or not out_path.is_file():
        sys.stderr.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        raise SystemExit(
            f"当前 CLI 采集失败（rc={proc.returncode}）；"
            "停止，不写 fixture")
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    session_ids = [str(item) for item in payload.get("session_ids") or []]
    attachment_ids = [
        str(item) for item in payload.get("attachment_ids") or []]
    tokens = _token_pairs(run_dir, code_dir)
    return {
        "payload": _normalize_value(payload, tokens, session_ids,
                                    attachment_ids),
        "run_dir": run_dir,
    }


def _first_diff(left, right, path="<root>"):
    if type(left) is not type(right):
        return f"{path}: 类型不同 {type(left).__name__} != {type(right).__name__}"
    if isinstance(left, dict):
        if set(left) != set(right):
            return f"{path}: 键不同 {sorted(set(left) ^ set(right))[:5]}"
        for key in sorted(left):
            found = _first_diff(left[key], right[key], f"{path}.{key}")
            if found:
                return found
        return None
    if isinstance(left, list):
        if len(left) != len(right):
            return f"{path}: 长度不同 {len(left)} != {len(right)}"
        for index, (a, b) in enumerate(zip(left, right)):
            found = _first_diff(a, b, f"{path}[{index}]")
            if found:
                return found
        return None
    if left != right:
        return f"{path}: {left!r} != {right!r}"
    return None


def _write_fixture(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="\n") as handle:
        json.dump(data, handle, ensure_ascii=False, indent=2, sort_keys=True)
        handle.write("\n")


def _fixture_meta(base: dict, runs: int) -> dict:
    return {
        "source": ("current CLI surface（dev_self_maintain 冻结；"
                   "临时 workdir + fake LLM/adapter，不触网）"),
        "frozen_at": "2026-12-09",
        "freeze_task": "OUT-000639 / REPORT-000640",
        "capture_script": "code/deeparche/tests/migration/capture_current_cli.py",
        "probe": "code/deeparche/tests/support/current_cli_probe.py",
        "interpreter_python": base.get("meta", {}).get("probe_python", ""),
        "package_version": base.get("meta", {}).get("version", ""),
        "normalized": ["ansi", "<SCRATCH>", "<SCRATCH_ROOT>",
                       "<SCRATCH_NAME>", "<SCRATCH_ROOT_NAME>",
                       "<WORK_RUNTIME>", "<WORKDIR>", "<HOME>", "<TMP>",
                       "<CODE>", "<REPO>", "<SESSION_ID>",
                       "<ATTACHMENT_ID>", "<TS>", "<ELAPSED>",
                       "<EVENT_ID>", "<LEASE_ID>", "<GENERATION>",
                       "tok/s removed"],
        "runs_compared": int(runs),
        "deterministic": True,
        "legacy_reference": "code/deeparche/tests/fixtures/legacy_cli"
                            "（历史参考；不覆盖）",
    }


def _write_outputs(base: dict, out_dir: Path, runs: int) -> dict:
    """把一次采集结果写成 fixture 文件；返回 commands 便于打印统计。"""
    meta = _fixture_meta(base, runs)
    startup = {"_meta": meta, **base["startup"]}
    commands = {"_meta": meta, **base["commands"]}
    behaviors = {"_meta": meta, **base["behaviors"]}
    _write_fixture(out_dir / "current_startup.json", startup)
    _write_fixture(out_dir / "current_commands.json", commands)
    _write_fixture(out_dir / "current_behaviors.json", behaviors)
    golden = "\n".join(str(line) for line in base["golden"]) + "\n"
    (out_dir / "current_display_golden.txt").write_text(
        golden, encoding="utf-8", newline="\n")
    return commands


def _print_capture_summary(commands: dict) -> None:
    print(f"startup commands：{commands['startup_count']} · "
          f"completion canonical：{commands['completion']['canonical_count']}")


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--code-dir", default=str(CODE_DIR))
    parser.add_argument("--repo-root", default=str(REPO))
    parser.add_argument("--out", default=str(FIXTURES_DIR))
    parser.add_argument("--runs", type=int, default=2)
    parser.add_argument(
        "--compare", action="store_true",
        help="采集到临时目录并与 current + expected changes 比较；不写 fixture")
    parser.add_argument(
        "--expected", default=str(FIXTURES_DIR / "current_expected_changes.json"),
        help="--compare 使用的已批准差异 manifest")
    args = parser.parse_args()
    code_dir = Path(args.code_dir).resolve()
    repo_root = Path(args.repo_root).resolve()
    if not (code_dir / "deeparche" / "__init__.py").is_file():
        print(f"当前树不存在或不是 git worktree：{code_dir}", file=sys.stderr)
        return 2

    runs = [_run_probe(code_dir, repo_root)
            for _ in range(max(2, int(args.runs)))]
    base = runs[0]["payload"]
    for index, run in enumerate(runs[1:], start=2):
        diff = _first_diff(base, run["payload"])
        if diff:
            print(f"两次采集归一化结果不一致：{diff}", file=sys.stderr)
            return 3
    print("两次采集归一化结果一致")

    if args.compare:
        from deeparche.tests._test_bootstrap import scratch_path
        from deeparche.tests.migration import compare_cli_surface

        out_dir = Path(scratch_path("cli_surface_compare_"))
        commands = _write_outputs(base, out_dir, len(runs))
        _print_capture_summary(commands)
        try:
            result = compare_cli_surface.compare_dirs(
                FIXTURES_DIR, out_dir, Path(args.expected))
        except ValueError as exc:
            print(f"❌ capture --compare 失败：{exc}", file=sys.stderr)
            return 2
        for diff in result.declared:
            print(f"  [已声明 {diff.declared_by}] "
                  f"{diff.fixture}:{diff.path} ({diff.kind})")
        if result.undeclared:
            for diff in result.undeclared:
                print(f"  ❌ [未声明] {diff.fixture}:{diff.path} "
                      f"({diff.kind}) {diff.current!r} -> {diff.final!r}",
                      file=sys.stderr)
            print("❌ capture --compare 存在未声明差异；"
                  "current fixture 不得为此更新。", file=sys.stderr)
            return 1
        if not result.diffs:
            print("✅ capture --compare：final 与 current 零差异")
        else:
            print("✅ capture --compare：差异均在 expected changes 声明范围内")
        return 0

    meta = _fixture_meta(base, len(runs))
    out_dir = Path(args.out)
    commands = _write_outputs(base, out_dir, len(runs))
    print(f"已写入 fixtures：{out_dir}")
    _print_capture_summary(commands)
    print(f"版本：{meta['package_version']} · 解释器："
          f"{meta['interpreter_python']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
