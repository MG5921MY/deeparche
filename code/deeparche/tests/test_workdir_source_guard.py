#!/usr/bin/env python3
"""落点单源守卫的**红/绿**自测（2026-10-01；2026-10-13 扩判据二）。

做法：把探针写进**临时目录**（`--root` 指定），**不污染仓库树** ——
比"在 product/ 下写探针再删"更干净，也不会与并发写者互相干扰。

覆盖：
1. 绿：真仓库（`code/deeparche`）无违规；
2. 红：`work_dir=os.getcwd()` / 字面量 / 全大写常量 —— 三类都检出；
   以及**判据二**：直接构造 `FileSessionStore(...)` ⇒ 红；
3. 绿：同样位置写 `work_dir=resolve_work_dir(...)` 与 `make_session_store(...)` ⇒ 放行。

运行：python tests/test_workdir_source_guard.py
"""

import os
import subprocess
import sys

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

import tempfile
from pathlib import Path

_GUARD = Path(code_dir) / "deeparche" / "scripts" / "check_workdir_source.py"


def _run(root: Path) -> tuple[int, str]:
    from deeparche.core.environment import NO_WINDOW_FLAGS
    proc = subprocess.run(
        [sys.executable, str(_GUARD), "--root", str(root)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=120,
        creationflags=NO_WINDOW_FLAGS,
    )
    return proc.returncode, (proc.stdout or "") + (proc.stderr or "")


def _probe(root: Path, body: str) -> None:
    """在产品子目录放一个探针模块。"""
    target = root / "product" / "_probe_workdir.py"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(body, encoding="utf-8")


def test_real_tree_is_green():
    """真仓库（扁平扫描 product/**）必须无违规。"""
    code, out = _run(Path(code_dir))
    assert code == 0, f"真仓库应绿，实际 {code}：\n{out[-600:]}"
    assert "单源" in out, out[-200:]
    print("✅ 真仓库绿（work_dir 无直传）")


def test_red_cases_detected():
    """三类违规 + 判据二（直接构造会话存储）都要被检出（红）。"""
    tmp = Path(tempfile.mkdtemp(prefix="wd_guard_"))
    _probe(tmp, "import os\n\n\ndef f():\n"
                "    return dict(work_dir=os.getcwd())\n")
    code, out = _run(tmp)
    assert code == 1 and "cwd()" in out, f"cwd 直传应红：{code}\n{out[-400:]}"

    _probe(tmp, "def f():\n    return dict(work_dir='E:/hard/coded')\n")
    code, out = _run(tmp)
    assert code == 1 and "字面量" in out, f"字面量应红：{code}\n{out[-400:]}"

    _probe(tmp, "REPO = 'x'\n\n\ndef f():\n    return dict(work_dir=REPO)\n")
    code, out = _run(tmp)
    assert code == 1 and "模块常量" in out, f"常量应红：{code}\n{out[-400:]}"

    # 判据二：直接构造会话存储（此前逃过判据一的真实缺陷形态——路径常量直传）
    _probe(tmp, "from deeparche.orch.session import FileSessionStore\n\n\n"
                "def f(d):\n    return FileSessionStore(d)\n")
    code, out = _run(tmp)
    assert code == 1 and "FileSessionStore" in out, \
        f"直接构造会话存储应红：{code}\n{out[-400:]}"

    # 判据二·**实参形态**（F7 2026-10-13）：换入口名挡不住"相对常量直传"
    # （`make_session_store(SESSIONS_DIR)` 正是判据二要堵的那个缺陷形态）
    _probe(tmp, "from deeparche.product.orch import paths\n\n\n"
                "def f():\n    return make_session_store(paths.SESSIONS_DIR)\n")
    code, out = _run(tmp)
    assert code == 1 and "模块常量" in out, \
        f"工厂实参传相对常量应红：{code}\n{out[-400:]}"

    _probe(tmp, "def f():\n    return make_session_store('.deeparche/sessions')\n")
    code, out = _run(tmp)
    assert code == 1 and "字面量" in out, \
        f"工厂实参传字面量应红：{code}\n{out[-400:]}"

    _probe(tmp, "import os\n\n\ndef f():\n    return make_session_store(os.getcwd())\n")
    code, out = _run(tmp)
    assert code == 1 and "cwd()" in out, \
        f"工厂实参传 cwd 应红：{code}\n{out[-400:]}"
    print("✅ 六类违规均检出（cwd / 字面量 / 模块常量 / 直接构造 / 工厂实参三类形态）")


def test_reenrty_call_is_green():
    """改成 `resolve_work_dir(...)` / `make_session_store(<由 work_dir 派生>)` ⇒ 放行。"""
    tmp = Path(tempfile.mkdtemp(prefix="wd_guard_ok_"))
    _probe(tmp, "def resolve_work_dir(x=None):\n    return 'x'\n\n\n"
                "def sessions_dir(wd):\n    return wd\n\n\n"
                "def make_session_store(d):\n    return d\n\n\n"
                "def f(wd):\n    return dict(work_dir=resolve_work_dir('E:/ok'))\n\n\n"
                "def g(wd):\n    return make_session_store(sessions_dir(wd))\n")
    code, out = _run(tmp)
    assert code == 0, f"经入口应绿：{code}\n{out[-400:]}"
    print("✅ 经 resolve_work_dir() / make_session_store(work_dir 派生) ⇒ 放行")


TESTS = [test_real_tree_is_green, test_red_cases_detected, test_reenrty_call_is_green]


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
        print(f"\nwork_dir 守卫测试失败 {len(failures)}/{len(TESTS)} ❌：{failures}")
        return 1
    print(f"\nwork_dir 守卫测试全部通过 ✅（{len(TESTS)} 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
