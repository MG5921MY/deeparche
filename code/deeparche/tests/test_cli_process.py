#!/usr/bin/env python3
"""CLI 真实子进程测试（2026-09-10 Phase 4——真进程冒烟）。

覆盖：
- `--version` 退出 0 且输出含版本号（真实导入链完整）
- `--help` 退出 0 且含 usage
- 旧 bootstrap flag `--provider`：主 parser 不再接受（独立 config auth 才有）
"""

import os
import subprocess
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

_PY = sys.executable
_ENV = {**os.environ, "PYTHONPATH": str(code_dir), "PYTHONIOENCODING": "utf-8"}

_TOML = """\
[providers.fake]
name = "Fake"
base_url = "https://fake.local"
api_key = "${FAKE_KEY}"
protocol = "compatible"
models = ["m"]
default_model = "m"
"""


def _run(args: list[str], cwd: str) -> subprocess.CompletedProcess:
    from deeparche.core.environment import NO_WINDOW_FLAGS
    return subprocess.run([_PY, "-m", "deeparche.product.cli", *args], cwd=cwd,
                          env=_ENV, capture_output=True, text=True,
                          encoding="utf-8", errors="replace", timeout=180,
                          creationflags=NO_WINDOW_FLAGS)


def test_version_and_help():
    work = tempfile.mkdtemp(prefix="cliproc_")
    r = _run(["--version"], work)
    assert r.returncode == 0, (r.returncode, r.stdout, r.stderr)
    out = r.stdout + r.stderr
    assert any(ch.isdigit() for ch in out), out
    r2 = _run(["--help"], work)
    out2 = r2.stdout + r2.stderr
    assert r2.returncode == 0, (r2.returncode, out2)
    assert "usage" in out2.lower(), out2[:300]
    print("✅ CLI 真实进程：--version / --help（退出 0）")


def test_provider_flag_removed():
    work = tempfile.mkdtemp(prefix="cliproc_")
    write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
    r = _run(["--provider", "nonexistent", "--task", "hi"], work)
    out = r.stdout + r.stderr
    assert r.returncode == 2, (r.returncode, out[-400:])
    assert "unrecognized" in out.lower() or "provider" in out, out[-400:]
    print("✅ CLI 真实进程：旧 --provider 已被主 parser 拒绝")


if __name__ == "__main__":
    setup_stdout()
    test_version_and_help()
    test_provider_flag_removed()
    print("CLI 进程测试全部通过 ✅")
