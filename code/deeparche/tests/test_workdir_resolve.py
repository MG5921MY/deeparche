#!/usr/bin/env python3
"""work_dir 统一解析入口测试（2026-10-01 —— 命令面补全批次·第 1 步）。

覆盖 `deeparche.product.orch.config.resolve_work_dir` 的**唯一契约**：

1. 不指定 ⇒ 与历史行为**逐字节一致**（`os.getcwd()` 原样，**不做 resolve**）；
2. 指定 ⇒ 归一化（`expanduser` + `resolve`：绝对化 / 去 `..` / 解析链接）；
3. 空串 / 纯空白 / `None` ⇒ 一律走默认分支（不把空值当路径）；
4. 接受 `Path` 对象（宿主面传进来的是 Path）。

为什么第 1 条最要紧：`Path.resolve()` 在 Windows 会解析 junction（本仓 `.tmp/参考项目/*`
就是 junction）⇒ 默认分支一旦归一化，配置发现与会话目录会指向另一个字符串 ⇒ 行为漂移 ✗。

运行：python tests/test_workdir_resolve.py
"""

import os
import sys

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

import tempfile
from pathlib import Path

from deeparche.product.orch.config import resolve_work_dir


def test_default_is_verbatim_cwd():
    """不指定 ⇒ 逐字节等于 os.getcwd()（**不得**做 resolve/去尾斜杠）。"""
    got = resolve_work_dir()
    assert got == os.getcwd(), f"默认分支必须原样返回 cwd：{got!r} != {os.getcwd()!r}"
    assert isinstance(got, str), type(got)
    print("✅ 默认分支 = os.getcwd() 原样（逐字节一致）")


def test_none_and_blank_use_default():
    """None / "" / 空白 ⇒ 一律默认（不把空值当路径）。"""
    cwd = os.getcwd()
    for value in (None, "", "   "):
        got = resolve_work_dir(value)
        assert got == cwd, f"{value!r} 应走默认分支：{got!r}"
    print("✅ None/空串/空白 ⇒ 默认分支")


def test_specified_is_normalized():
    """指定 ⇒ 绝对化 + 去 `..`（+ 解析链接）。"""
    tmp = Path(tempfile.mkdtemp(prefix="wd_resolve_")).resolve()
    sub = tmp / "a" / "b"
    sub.mkdir(parents=True)
    weird = str(sub / ".." / ".." / "a" / "b")          # 含 .. 的相对路径写法
    assert resolve_work_dir(weird) == str(sub), resolve_work_dir(weird)
    assert resolve_work_dir(str(sub)) == str(sub)
    assert resolve_work_dir(sub) == str(sub), "应接受 Path 对象"
    # 相对路径按**当前进程 cwd** 解析（与 os.path.abspath 同语义）
    old = os.getcwd()
    os.chdir(str(tmp))
    try:
        assert resolve_work_dir("a/b") == str(sub), resolve_work_dir("a/b")
    finally:
        os.chdir(old)
    print("✅ 指定分支 = expanduser + resolve（去 .. / 接受 Path / 相对转绝对）")


def test_tilde_expansion():
    """`~` 必须展开（用户从 shell 习惯写 `--work-dir ~/proj`）。"""
    home = Path.home()
    got = resolve_work_dir("~")
    assert got == str(home.resolve()), f"{got!r} != {home.resolve()!r}"
    assert "~" not in got, got
    print("✅ 指定分支支持 ~ 展开")


TESTS = [
    test_default_is_verbatim_cwd,
    test_none_and_blank_use_default,
    test_specified_is_normalized,
    test_tilde_expansion,
]


def main() -> int:
    setup_stdout()
    failures = []
    for test in TESTS:
        try:
            test()
        except Exception as exc:  # noqa: BLE001 —— 测试驱动要报全部失败
            failures.append(test.__name__)
            print(f"❌ {test.__name__}: {type(exc).__name__}: {exc}")
    if failures:
        print(f"\nwork_dir 解析测试失败 {len(failures)}/{len(TESTS)} ❌：{failures}")
        return 1
    print(f"\nwork_dir 解析测试全部通过 ✅（{len(TESTS)} 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
