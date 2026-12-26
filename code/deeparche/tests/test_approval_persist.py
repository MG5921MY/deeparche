#!/usr/bin/env python3
"""审批模式**落盘**测试（2026-09-30）——修用户反馈"切换审批模式配置文件不同步"。

为什么用独立文件（不复用 `test_approval_modes.py` 的 ctx 桩）：
本组判据的核心是**配置文件与进程外视角**（"重启后还在吗"），不需要命令上下文；
子进程读回比任何桩都更接近用户真实场景（真·新进程 → 真·重新读盘）。

判据：
  P1 三模式落盘 → **子进程**读回 `config_mode` 与选定模式一致（= 重启后仍生效）
  P2 保留性：已有注释/其它节/未知键/规则逐字保留（只动目标键行）
  P3 幂等：重复落盘同一模式不新增行、不产生差异
  P4 非法 TOML → 拒写（文件字节不变）
  P5 reviewer 未配置 provider → **拒写**（防"下次装配直接崩"）+ 无文件产生
  P6 `status()` 契约：字段齐备、`persisted` 语义正确（覆盖 vs 配置）

运行：python tests/test_approval_persist.py
"""

import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.product.orch import approval_modes as modes
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401

PRISTINE = """# 用户注释（必须保留）
[approval]
tool_confirmation = false  # 行内注释
unknown_key = "keep-me"

[permissions]
rules = [{ tool = "shell_exec", resource = "cmd:rm -rf*", action = "deny" }]
"""


def _ws() -> Path:
    return Path(tempfile.mkdtemp(prefix="approval_persist_"))


def _fresh_process_mode(work_dir: Path) -> str:
    """**真·新进程**读回（模拟重启——用户诉求的核心判据）。"""
    code = (
        f"import sys; sys.path.insert(0, r'{code_dir}');"
        "from deeparche.product.orch import approval_modes as M;"
        f"print(M.config_mode(r'{work_dir}'))"
    )
    from deeparche.core.environment import NO_WINDOW_FLAGS
    out = subprocess.run([sys.executable, "-c", code], capture_output=True,
                         text=True, encoding="utf-8", timeout=120,
                         check=False, creationflags=NO_WINDOW_FLAGS)
    assert out.returncode == 0, out.stderr[-400:]
    return out.stdout.strip().splitlines()[-1]


def test_p1_three_modes_survive_restart():
    """P1：三模式落盘后**新进程**读回一致（重启仍生效）。"""
    d = _ws()
    try:
        for mode in ("full", "manual"):
            modes._reset_for_tests()
            res = modes.persist_mode(str(d), mode)
            assert res["verified"], res
            assert _fresh_process_mode(d) == mode, f"{mode}: 新进程读回不一致"
        # reviewer：本机无 provider → 拒写（P5 详测），故不并入本循环
        print("✅ P1 落盘后新进程读回一致（full/manual 重启仍生效）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_p2_preservation():
    """P2：只动目标键行——注释/其它节/未知键/规则逐字保留。"""
    d = _ws()
    try:
        p = d / ".deeparche" / "permissions.toml"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(PRISTINE, encoding="utf-8")
        modes._reset_for_tests()
        modes.persist_mode(str(d), "manual")
        out = p.read_text(encoding="utf-8")
        assert "# 用户注释（必须保留）" in out, "注释丢失"
        assert 'unknown_key = "keep-me"' in out, "未知键丢失"
        assert "[permissions]" in out and "action = \"deny\"" in out, "规则节丢失"
        assert "tool_confirmation = true" in out, "目标键未更新"
        print("✅ P2 保留性（注释/未知键/规则节逐字保留）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_p3_idempotent():
    """P3：重复落盘不产生差异（幂等）+ **不往项目里新建配置**。

    两项都是"读写同源"的直接推论（2026-10-03 配置来源统一）：
    - 项目目录无任何配置 ⇒ 工作区 = **用户级**（创建点）⇒ 两份域真源都写用户级；
    - 于是项目目录里**不得出现任何配置文件**——那正是闭环自破坏的入口
      （自建的小文件下次会成为来源、遮蔽用户级配置 ⇒ 误判"未配置供应商"）。
    """
    d = _ws()
    try:
        from deeparche.product.orch.config import (
            config_write_target,
            permission_write_target,
        )
        p = Path(permission_write_target(str(d)))
        q = Path(config_write_target(str(d)))
        modes._reset_for_tests()
        modes.persist_mode(str(d), "manual")
        assert p.is_file() and q.is_file(), (p, q)
        assert not (d / ".deeparche").exists(), \
            f"来源=用户级时不得在项目里新建配置：{(d / '.deeparche')}"
        before = (p.read_bytes(), q.read_bytes())
        modes.persist_mode(str(d), "manual")
        assert (p.read_bytes(), q.read_bytes()) == before, "重复落盘产生差异"
        print("✅ P3 幂等（重复落盘字节不变 · 与读同址 · 项目零新建）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_p4_invalid_toml_refused():
    """P4：目标 TOML 非法 → 拒写（文件字节不变）。"""
    d = _ws()
    try:
        p = d / ".deeparche" / "permissions.toml"
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"[approval\ntool_confirmation = false\n")
        before = p.read_bytes()
        modes._reset_for_tests()
        try:
            modes.persist_mode(str(d), "full")
            raise AssertionError("非法 TOML 竟被写入")
        except Exception as exc:      # noqa: BLE001 —— 拒写异常类型见 config_write
            assert "拒" in str(exc) or "非法" in str(exc), str(exc)[:120]
        assert p.read_bytes() == before, "拒写时文件被改动"
        print("✅ P4 非法 TOML 拒写（文件不变）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_p5_reviewer_refused_without_provider():
    """P5：reviewer 无 provider → **拒写**（否则下次装配直接崩）+ 不留半份。"""
    d = _ws()
    try:
        modes._reset_for_tests()
        reason = modes.reviewer_precheck(str(d))
        if reason is None:
            print("⏭ P5 本机已配置 reviewer provider——跳过拒写断言")
            return
        try:
            modes.persist_mode(str(d), "reviewer")
            raise AssertionError("reviewer 不可用竟落盘")
        except ValueError as exc:
            assert "reviewer" in str(exc), str(exc)[:120]
        assert not (d / ".deeparche" / "deeparche.toml").exists(), \
            "拒写却产生了文件（半份配置）"
        print(f"✅ P5 reviewer 拒写（原因：{reason[:70]}…）+ 无半份文件")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_p6_status_contract():
    """P6：status() 字段契约 + persisted 语义（覆盖 vs 配置）。"""
    d = _ws()
    try:
        modes._reset_for_tests()
        modes.persist_mode(str(d), "full")
        st = modes.status(str(d))
        for key in ("mode", "label", "config_mode", "override", "source",
                    "options", "labels", "config_file", "reviewer_file",
                    "persisted"):
            assert key in st, f"status 缺字段 {key}"
        assert st["mode"] == "full" and st["persisted"] is True, st
        assert st["source"] == "config"
        # 会话覆盖 → source=override 且 persisted=False（配置文件未被改）
        modes.set_mode(str(d), "manual")
        st2 = modes.status(str(d))
        assert st2["source"] == "override" and st2["persisted"] is False, st2
        assert st2["config_mode"] == "full", st2
        print("✅ P6 status 契约（字段齐备 · persisted/来源语义正确）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    tests = [
        test_p1_three_modes_survive_restart,
        test_p2_preservation,
        test_p3_idempotent,
        test_p4_invalid_toml_refused,
        test_p5_reviewer_refused_without_provider,
        test_p6_status_contract,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 —— 运行器须跑完全部用例
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n审批落盘测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n审批落盘测试全部通过 ✅（{len(tests)} 项）")
