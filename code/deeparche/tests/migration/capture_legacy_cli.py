#!/usr/bin/env python3
"""R0 旧 CLI oracle 采集工具（只读旧树，不修改旧树，不进入产品运行路径）。

用法（仓库根）：

    python code/deeparche/tests/migration/capture_legacy_cli.py

默认读取 `.tmp/legacy-cli` @ e6a2b5ee，跑两遍独立采集并比较归一化结果，
一致后写入 `code/deeparche/tests/fixtures/legacy_cli/`。旧树缺失/依赖不可用
时失败退出，不写 fixture、不猜测。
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
FIXTURES_DIR = TESTS_DIR / "fixtures" / "legacy_cli"
SUPPORT_PROBE = TESTS_DIR / "support" / "legacy_cli_probe.py"
DEFAULT_LEGACY = REPO.joinpath(".tmp", "legacy-cli")

if str(CODE_DIR) not in sys.path:
    sys.path.insert(0, str(CODE_DIR))

_ANSI = re.compile(r"\x1b\[[0-9;]*[A-Za-z]")
_ISO_TS = re.compile(
    r"\b\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?Z?\b")


def _normalize_value(value, tokens, session_ids):
    if isinstance(value, dict):
        return {key: _normalize_value(item, tokens, session_ids)
                for key, item in sorted(value.items())}
    if isinstance(value, list):
        return [_normalize_value(item, tokens, session_ids) for item in value]
    if isinstance(value, str):
        text = _ANSI.sub("", value)
        for raw, token in tokens:
            if not raw:
                continue
            text = text.replace(raw, token)
            text = text.replace(raw.replace("\\", "/"), token)
        for session_id in session_ids:
            if session_id:
                text = text.replace(session_id, "<SESSION_ID>")
        text = _ISO_TS.sub("<TS>", text)
        return text
    return value


def _token_pairs(run_dir: Path, legacy_root: Path):
    pairs = [
        (str(run_dir / "work_runtime"), "<WORK_RUNTIME>"),
        (str(run_dir / "work"), "<WORKDIR>"),
        (str(run_dir / "home"), "<HOME>"),
        (str(run_dir / "tmp"), "<TMP>"),
        (str(run_dir.parent), "<SCRATCH_ROOT>"),
        (str(run_dir), "<SCRATCH>"),
        (str(legacy_root / "code"), "<LEGACY_CODE>"),
        (str(legacy_root), "<LEGACY>"),
        (str(REPO), "<REPO>"),
        (run_dir.name, "<SCRATCH_NAME>"),
        (run_dir.parent.name, "<SCRATCH_ROOT_NAME>"),
    ]
    return sorted(pairs, key=lambda pair: len(pair[0]), reverse=True)


def _run_probe(legacy_root: Path, legacy_commit: str) -> dict:
    from deeparche.tests._test_bootstrap import scratch_path

    run_dir = Path(scratch_path("legacy_cli_capture_"))
    for name in ("work", "work_runtime", "home", "tmp"):
        (run_dir / name).mkdir(parents=True, exist_ok=True)
    out_path = run_dir / "capture.json"
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env.update({
        "PYTHONPATH": str(legacy_root / "code"),
        "PYTHONUTF8": "1",
        "PYTHONDONTWRITEBYTECODE": "1",
        "DACH_ALLOW_NEWER_PY": "1",
        "DACH_REPO_ROOT": str(REPO),
        "LEGACY_FAKE_KEY": "k",
        "HOME": str(run_dir / "home"),
        "USERPROFILE": str(run_dir / "home"),
        "APPDATA": str(run_dir / "home"),
        "TEMP": str(run_dir / "tmp"),
        "TMP": str(run_dir / "tmp"),
        "TMPDIR": str(run_dir / "tmp"),
    })
    proc = subprocess.run(
        [sys.executable, str(SUPPORT_PROBE),
         "--legacy-root", str(legacy_root),
         "--work-root", str(run_dir),
         "--out", str(out_path),
         "--legacy-commit", legacy_commit,
         "--repo-root", str(REPO)],
        cwd=str(run_dir), env=env, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=600,
    )
    if proc.returncode != 0 or not out_path.is_file():
        sys.stderr.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        raise SystemExit(
            f"旧 CLI 采集失败（rc={proc.returncode}）；"
            "停止，不写 fixture")
    payload = json.loads(out_path.read_text(encoding="utf-8"))
    session_ids = [str(item) for item in payload.get("session_ids") or []]
    tokens = _token_pairs(run_dir, legacy_root)
    return {
        "payload": _normalize_value(payload, tokens, session_ids),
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


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--legacy-root", default=str(DEFAULT_LEGACY))
    parser.add_argument("--out", default=str(FIXTURES_DIR))
    parser.add_argument("--runs", type=int, default=2)
    args = parser.parse_args()
    legacy_root = Path(args.legacy_root).resolve()
    if not (legacy_root / "code" / "deeparche" / "__init__.py").is_file():
        print(f"旧树不存在或不是 git worktree：{legacy_root}", file=sys.stderr)
        return 2
    legacy_commit = subprocess.run(
        ["git", "-C", str(legacy_root), "rev-parse", "HEAD"],
        capture_output=True, text=True, encoding="utf-8",
    ).stdout.strip()

    runs = [_run_probe(legacy_root, legacy_commit)
            for _ in range(max(2, int(args.runs)))]
    base = runs[0]["payload"]
    for index, run in enumerate(runs[1:], start=2):
        diff = _first_diff(base, run["payload"])
        if diff:
            print(f"两次采集归一化结果不一致：{diff}", file=sys.stderr)
            return 3

    meta = {
        "source": "legacy CLI oracle（只读旧树，临时 workdir + fake LLM/adapter）",
        "legacy_commit": legacy_commit,
        "legacy_version": base.get("meta", {}).get("legacy_version", ""),
        "capture_script": "code/deeparche/tests/migration/capture_legacy_cli.py",
        "probe": "code/deeparche/tests/support/legacy_cli_probe.py",
        "interpreter_python": base.get("meta", {}).get("probe_python", ""),
        "normalized": ["ansi", "<SCRATCH>", "<SCRATCH_ROOT>", "<SCRATCH_NAME>",
                       "<SCRATCH_ROOT_NAME>", "<WORK_RUNTIME>", "<WORKDIR>",
                       "<HOME>", "<TMP>", "<LEGACY_CODE>", "<LEGACY>",
                       "<REPO>", "<SESSION_ID>", "<TS>"],
        "runs_compared": len(runs),
        "deterministic": True,
    }
    out_dir = Path(args.out)
    startup = {"_meta": meta, **base["startup"]}
    commands = {"_meta": meta, **base["commands"]}
    runtime = {"_meta": meta, **base["runtime"]}
    behaviors = {"_meta": meta, **base["behaviors"]}
    _write_fixture(out_dir / "startup.json", startup)
    _write_fixture(out_dir / "commands.json", commands)
    _write_fixture(out_dir / "runtime.json", runtime)
    _write_fixture(out_dir / "behaviors.json", behaviors)
    golden = "\n".join(str(line) for line in base["golden"]) + "\n"
    (out_dir / "startup.golden.txt").write_text(
        golden, encoding="utf-8", newline="\n")
    print(f"已写入 fixtures：{out_dir}")
    print(f"legacy commit：{legacy_commit}")
    print(f"startup commands：{commands['startup_count']} · "
          f"registry canonical：{commands['registry']['canonical_count']}")
    print(f"旧树版本：{meta['legacy_version']} · 解释器："
          f"{meta['interpreter_python']}")
    print("两次采集归一化结果一致")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
