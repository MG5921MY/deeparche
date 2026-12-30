#!/usr/bin/env python3
"""统一配置管理器测试（2026-09-30，目标 ③ 内核切片）。

判据：
  C1 备份命名严格 = `config_backup/<类型>/<name>.<后缀>.bak.YYYY-MM-DD-HH-mm-ss`
  C2 set → 回读一致 + 产生备份 + **注释/未知键/键序逐字保留**
  C3 unset → **只删该键行**（同节它键/注释/顺序保留）
  C4 新文件（无原内容）→ 不产生空备份（backup 返回 None）
  C5 非法 TOML → 写前拒绝（不损坏文件）
  C6 restore → 内容回到备份态，且**恢复前也备份**（可再回退）
  C7 键路径寻址（`a.b.c`）与缺失语义（default / _MISSING）

运行：python tests/test_config_manager.py
"""

import hashlib
import os
import pathlib
import shutil
import stat
import sys
import tempfile
import tomllib
from datetime import datetime

code_dir = pathlib.Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.product.orch.config_manager import (
    ConfigManager,
    backup_path,
    split_key_path,
)
from deeparche.product.orch.config_write import ConfigWriteError
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401


def _ws() -> pathlib.Path:
    return pathlib.Path(tempfile.mkdtemp(prefix="cfg_mgr_"))


_BASE = """# 用户注释（必须保留）
[approval]
tool_confirmation = true  # 行内注释

[model_calls.reviewer]
enabled = false
# 手写说明
provider = "x"

[demo]
demo_key = "normal"
unknown_key = 1         # 未知键
"""


def test_c1_backup_naming():
    d = _ws()
    try:
        p = d / "deeparche.toml"
        bp = backup_path(p, now=datetime(2026, 10, 1, 12, 34, 56))  # noqa: DTZ001 —— 备份戳按本机本地时间（有意 naive）
        assert bp.parent.name == "deeparche", bp
        assert bp.parent.parent.name == "config_backup", bp
        assert bp.name == "deeparche.toml.bak.2026-10-01-12-34-56", bp.name
        assert split_key_path("a.b.c") == ("a.b", "c")
        assert split_key_path("k") == ("", "k")
        print("✅ C1 备份命名与键路径拆分")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c2_set_preserves_and_verifies():
    d = _ws()
    try:
        p = d / "deeparche.toml"
        p.write_text(_BASE, encoding="utf-8")
        m = ConfigManager(p)
        res = m.set("demo.demo_key", "large")
        assert res["verified"] is True, res
        assert res["backup"], "改前必须备份"
        out = p.read_text(encoding="utf-8")
        for keep in ("# 用户注释（必须保留）", "tool_confirmation = true  # 行内注释",
                     "# 手写说明", 'provider = "x"', "unknown_key = 1         # 未知键"):
            assert keep in out, f"丢失: {keep}"
        assert out.index("[approval]") < out.index("[model_calls.reviewer]") < out.index("[demo]")
        print("✅ C2 set 回读一致 + 注释/未知键/键序保留 + 有备份")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c3_unset_only_that_key():
    d = _ws()
    try:
        p = d / "deeparche.toml"
        p.write_text(_BASE, encoding="utf-8")
        m = ConfigManager(p)
        res = m.unset("demo.unknown_key")
        assert res["removed"] is True, res
        out = p.read_text(encoding="utf-8")
        assert "unknown_key" not in out
        assert 'demo_key = "normal"' in out and "# 用户注释（必须保留）" in out
        assert "# 行内注释" in out
        print("✅ C3 unset 只删该键行（注释/它键保留）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c20_unset_preserves_newline_bytes_mode_backup_restore():
    """C20：unset 保留原换行/字节/注释/键序/未知键/mode；backup/restore 往返；缺失不写。"""
    d = _ws()
    try:
        for label, nl in (("crlf", "\r\n"), ("lf", "\n")):
            p = d / f"unset_{label}.toml"
            original = _BASE.replace("\n", nl).encode("utf-8")
            p.write_bytes(original)
            if os.name == "posix":
                os.chmod(p, 0o600)
            before_mode = stat.S_IMODE(p.stat().st_mode)
            m = ConfigManager(p)
            res = m.unset("demo.demo_key")
            assert res["removed"] is True and res["changed"] is True, res
            assert res["backup"], "改前必须备份"
            target_line = 'demo_key = "normal"'
            expected = original.replace((target_line + nl).encode("utf-8"), b"", 1)
            assert expected != original
            after = p.read_bytes()
            assert after == expected, f"{label} unset 字节应只少目标键行"
            assert after != original
            assert (hashlib.sha256(after).hexdigest()
                    == hashlib.sha256(expected).hexdigest())
            assert (hashlib.sha256(after).hexdigest()
                    != hashlib.sha256(original).hexdigest())
            assert b"[approval]" in after and b"unknown_key = 1" in after
            assert "# 用户注释（必须保留）".encode("utf-8") in after
            assert "# 未知键".encode("utf-8") in after
            assert (after.index(b"[approval]")
                    < after.index(b"[model_calls.reviewer]")
                    < after.index(b"[demo]"))
            if nl == "\r\n":
                assert after.count(b"\r\n") == original.count(b"\r\n") - 1 > 0
                assert after.count(b"\n") == after.count(b"\r\n")
                assert after.count(b"\r") == after.count(b"\r\n")
            else:
                assert b"\r" not in after
                assert after.count(b"\n") == original.count(b"\n") - 1 > 0
            assert stat.S_IMODE(p.stat().st_mode) == before_mode, "unset 改了 mode"
            bp = pathlib.Path(res["backup"])
            assert bp.is_file() and bp.read_bytes() == original
            if os.name == "posix":
                assert before_mode == 0o600
                assert stat.S_IMODE(bp.stat().st_mode) == 0o600, "备份未继承源 mode"

            restored_res = m.restore(bp)
            assert restored_res["verified"] is True, restored_res
            restored = p.read_bytes()
            assert restored == original, f"{label} restore 往返字节不一致"
            assert (hashlib.sha256(restored).hexdigest()
                    == hashlib.sha256(original).hexdigest())
            assert pathlib.Path(restored_res["pre_backup"]).read_bytes() == after
            assert m.load() == tomllib.loads(
                original.decode("utf-8").replace("\r\n", "\n"))
            assert stat.S_IMODE(p.stat().st_mode) == before_mode, "restore 改了 mode"
            if nl == "\r\n":
                assert restored.count(b"\r\n") == original.count(b"\r\n") > 0
                assert restored.count(b"\n") == restored.count(b"\r\n")
            else:
                assert b"\r" not in restored
                assert restored.count(b"\n") == original.count(b"\n") > 0

            p_missing = d / f"missing_{label}.toml"
            p_missing.write_bytes(original)
            m_missing = ConfigManager(p_missing)
            missing_mode = stat.S_IMODE(p_missing.stat().st_mode)
            before_mtime = p_missing.stat().st_mtime_ns
            res_missing = m_missing.unset("demo.not_present")
            assert (res_missing["removed"] is False
                    and res_missing["changed"] is False), res_missing
            assert res_missing["backup"] is None
            assert p_missing.read_bytes() == original
            assert p_missing.stat().st_mtime_ns == before_mtime, "缺失键不得写盘"
            assert stat.S_IMODE(p_missing.stat().st_mode) == missing_mode
            assert not (p_missing.parent / "config_backup"
                        / p_missing.stem).exists(), "缺失键不得产生备份"
            assert m_missing._remove_key_line("demo", "not_present") is False
            assert p_missing.read_bytes() == original
            assert p_missing.stat().st_mtime_ns == before_mtime, \
                "空 section/缺失键不得写盘"
        print("✅ C20 unset 保留 CRLF/LF 字节/换行/mode + 注释/键序/未知键 + "
              "backup/restore 往返 + 缺失键不写不备份")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c4_new_file_no_empty_backup():
    d = _ws()
    try:
        p = d / "deeparche.toml"
        m = ConfigManager(p)
        assert m.backup() is None, "新文件不应产生空备份"
        res = m.set("demo.demo_key", "small")
        assert res["backup"] is None and res["verified"] is True, res
        print("✅ C4 新文件不产生空备份（且写入成功）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c14_explicit_empty_list_roundtrip():
    """OUT-000309：replace + [] 写回必须显式清空并可回读。"""
    d = _ws()
    try:
        p = d / "deeparche.toml"
        m = ConfigManager(p)
        res = m.set("tools.file.skip_dirs", [])
        assert res["verified"] is True and res["readback"] == [], res
        assert "skip_dirs = []" in p.read_text(encoding="utf-8")
        res2 = m.set("tools.file.skip_dirs", ["generated", "vendor"])
        assert res2["verified"] is True and res2["readback"] == ["generated", "vendor"], res2
        print("✅ C14 显式空数组/数组写回 + 回读一致")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c5_invalid_toml_refused():
    d = _ws()
    try:
        p = d / "deeparche.toml"
        bad = "[approval\ntool_confirmation = tru\n"
        p.write_text(bad, encoding="utf-8")
        m = ConfigManager(p)
        try:
            m.set("approval.tool_confirmation", False)
            raise AssertionError("非法 TOML 应拒写")
        except Exception as exc:  # noqa: BLE001 —— 期望 ConfigWriteError
            assert "TOML" in str(exc) or "非法" in str(exc), exc
        assert p.read_text(encoding="utf-8") == bad, "拒写时不得改动文件"
        print("✅ C5 非法 TOML 写前拒绝且文件未动")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c6_restore_and_pre_backup():
    d = _ws()
    try:
        p = d / "deeparche.toml"
        p.write_text(_BASE, encoding="utf-8")
        m = ConfigManager(p)
        r1 = m.set("demo.demo_key", "large")
        res = m.restore(r1["backup"])
        assert 'demo_key = "normal"' in p.read_text(encoding="utf-8"), "应回到备份态"
        assert res["pre_backup"], "恢复前也要备份（可再回退）"
        assert res["verified"] is True, res
        print("✅ C6 restore 回到备份态 + 恢复前备份 + 回读 verified")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c10_restore_rejects_outside_backup():
    """C10：restore 只接受备份目录内的直接文件。"""
    d = _ws()
    try:
        p = d / "deeparche.toml"
        p.write_text(_BASE, encoding="utf-8")
        outside = d / "outside.toml"
        outside.write_text(_BASE, encoding="utf-8")
        before = p.read_bytes()
        m = ConfigManager(p)
        try:
            m.restore(outside)
            raise AssertionError("备份目录外文件不应允许")
        except ValueError as exc:
            assert "直接文件" in str(exc), exc
        assert p.read_bytes() == before, "拒绝时目标不得变化"
        print("✅ C10 restore 拒绝备份目录外文件")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c11_restore_rejects_nested_or_traversal():
    """C11：restore 拒绝子目录与 ../ 穿越。"""
    d = _ws()
    try:
        p = d / "deeparche.toml"
        p.write_text(_BASE, encoding="utf-8")
        m = ConfigManager(p)
        bdir = backup_path(p).parent
        nested = bdir / "sub" / "evil.toml"
        nested.parent.mkdir(parents=True, exist_ok=True)
        nested.write_text(_BASE, encoding="utf-8")
        outside = d / "outside.toml"
        outside.write_text(_BASE, encoding="utf-8")
        before = p.read_bytes()
        for candidate in (nested, bdir / ".." / ".." / "outside.toml"):
            try:
                m.restore(candidate)
                raise AssertionError(f"应拒绝非直接备份: {candidate}")
            except (ValueError, FileNotFoundError) as exc:
                assert "直接文件" in str(exc) or "备份不存在" in str(exc), exc
        assert p.read_bytes() == before, "拒绝时目标不得变化"
        print("✅ C11 restore 拒绝子目录/../ 穿越")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c12_restore_rejects_invalid_toml():
    """C12：非法 TOML 在备份/写入前拒绝，目标与备份数不变。"""
    d = _ws()
    try:
        p = d / "deeparche.toml"
        p.write_text(_BASE, encoding="utf-8")
        m = ConfigManager(p)
        bp = backup_path(p)
        bp.parent.mkdir(parents=True, exist_ok=True)
        bp.write_text("[approval\ntool_confirmation = tru\n", encoding="utf-8")
        before = p.read_bytes()
        backup_dir = bp.parent.parent
        count_before = len(list(backup_dir.rglob("*.bak.*")))
        try:
            m.restore(bp)
            raise AssertionError("非法 TOML 不应恢复")
        except Exception as exc:  # ConfigWriteError
            assert "TOML" in str(exc) or "非法" in str(exc), exc
        assert p.read_bytes() == before, "非法恢复不得改动目标"
        assert len(list(backup_dir.rglob("*.bak.*"))) == count_before, \
            "非法恢复不得产生新备份"
        print("✅ C12 restore 拒绝非法 TOML（目标/备份不变）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c13_restore_valid_verified():
    """C13：合法备份恢复成功且 verified=True。"""
    d = _ws()
    try:
        p = d / "deeparche.toml"
        p.write_text(_BASE, encoding="utf-8")
        m = ConfigManager(p)
        bp = m.set("demo.demo_key", "large")["backup"]
        res = m.restore(bp)
        assert res["verified"] is True, res
        assert res["pre_backup"], res
        assert 'demo_key = "normal"' in p.read_text(encoding="utf-8")
        print("✅ C13 合法 restore verified=True")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c19_restore_preserves_newline_and_bytes():
    """C19：restore 保留备份原文换行/字节（CRLF/LF 回读语义一致）。"""
    d = _ws()
    try:
        for label, nl in (("crlf", "\r\n"), ("lf", "\n")):
            p = d / f"{label}.toml"
            original = _BASE.replace("\n", nl).encode("utf-8")
            p.write_bytes(original)
            m = ConfigManager(p)
            bp = m.backup()
            assert bp is not None, "应有备份"
            backup_bytes = bp.read_bytes()
            assert backup_bytes == original, "备份应为字节级原文 copy2"

            other_nl = "\n" if nl == "\r\n" else "\r\n"
            changed = _BASE.replace("normal", "changed").replace(
                "\n", other_nl).encode("utf-8")
            p.write_bytes(changed)
            res = m.restore(bp)
            assert res["verified"] is True, res
            pre = pathlib.Path(res["pre_backup"])
            assert pre.is_file() and pre.read_bytes() == changed, res

            restored = p.read_bytes()
            assert restored == backup_bytes, f"{label} restore 字节应与备份一致"
            assert (hashlib.sha256(restored).hexdigest()
                    == hashlib.sha256(backup_bytes).hexdigest()), label
            if nl == "\r\n":
                assert restored.count(b"\r\n") == backup_bytes.count(b"\r\n") > 0
                assert restored.count(b"\n") == restored.count(b"\r\n"), \
                    f"{label} 仍有 LF 行"
                assert restored.count(b"\r") == restored.count(b"\r\n"), \
                    f"{label} 仍有孤立 CR"
            else:
                assert b"\r" not in restored, f"{label} 出现 CR"
                assert restored.count(b"\n") == backup_bytes.count(b"\n") > 0
            expected = tomllib.loads(backup_bytes.decode("utf-8").replace(
                "\r\n", "\n"))
            assert m.load() == expected, f"{label} 语义回读不一致"
            assert bp.read_bytes() == backup_bytes, "备份文件本身不得被改动"

        # 非法 CRLF TOML 仍在写前拒绝（不写目标、不产生新备份）。
        p_bad = d / "bad_crlf.toml"
        p_bad.write_text(_BASE, encoding="utf-8")
        m_bad = ConfigManager(p_bad)
        bad_bp = backup_path(p_bad)
        bad_bp.parent.mkdir(parents=True, exist_ok=True)
        bad_bp.write_bytes(b"[approval\r\ntool_confirmation = tru\r\n")
        before_bad = p_bad.read_bytes()
        count_before = len(list(bad_bp.parent.parent.rglob("*.bak.*")))
        try:
            m_bad.restore(bad_bp)
            raise AssertionError("非法 CRLF TOML 不应恢复")
        except ConfigWriteError as exc:
            assert "TOML" in str(exc) or "非法" in str(exc), exc
        assert p_bad.read_bytes() == before_bad, "非法恢复不得改动目标"
        assert len(list(bad_bp.parent.parent.rglob("*.bak.*"))) == count_before, \
            "非法恢复不得产生新备份"

        # 非法 UTF-8 仍拒绝且不写盘。
        p_utf8 = d / "bad_utf8.toml"
        p_utf8.write_text(_BASE, encoding="utf-8")
        m_utf8 = ConfigManager(p_utf8)
        utf8_bp = backup_path(p_utf8)
        utf8_bp.parent.mkdir(parents=True, exist_ok=True)
        utf8_bp.write_bytes(b"[approval]\r\nk = \"\xff\"\r\n")
        before_utf8 = p_utf8.read_bytes()
        count_before_utf8 = len(list(utf8_bp.parent.parent.rglob("*.bak.*")))
        try:
            m_utf8.restore(utf8_bp)
            raise AssertionError("非法 UTF-8 不应恢复")
        except UnicodeDecodeError:
            pass
        assert p_utf8.read_bytes() == before_utf8, "非法 UTF-8 恢复不得改动目标"
        assert len(list(utf8_bp.parent.parent.rglob("*.bak.*"))) == count_before_utf8, \
            "非法 UTF-8 恢复不得产生新备份"
        print("✅ C19 restore 保留 CRLF/LF 原文换行/字节/hash + 语义回读 + 非法仍拒绝")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c8_set_unset_restore_preserve_mode():
    """C8：set/unset/restore 不降级已有 mode；备份文件/目录 mode 正确。"""
    if os.name != "posix":
        print("⏭️  非 POSIX：跳过 C8 mode 位断言（Windows 只 best-effort）")
        return
    d = _ws()
    try:
        p = d / "deeparche.toml"
        p.write_text(_BASE, encoding="utf-8")
        os.chmod(p, 0o600)
        m = ConfigManager(p)
        r = m.set("demo.demo_key", "large")
        assert stat.S_IMODE(p.stat().st_mode) == 0o600, "set 降级了 mode"
        bp = pathlib.Path(r["backup"])
        assert stat.S_IMODE(bp.stat().st_mode) == 0o600, "备份未继承源 mode"
        assert stat.S_IMODE(bp.parent.stat().st_mode) == 0o700, "类型备份目录非 0700"
        assert stat.S_IMODE(bp.parent.parent.stat().st_mode) == 0o700, \
            "config_backup 根目录非 0700"
        m.unset("demo.demo_key")
        assert stat.S_IMODE(p.stat().st_mode) == 0o600, "unset 降级了 mode"
        m.restore(r["backup"])
        assert stat.S_IMODE(p.stat().st_mode) == 0o600, "restore 降级了 mode"
        print("✅ C8 set/unset/restore 保留 0600 · 备份文件继承 · 目录 0700")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c9_write_sections_backup_and_verify():
    """C9：write_sections 先备份再写 + 回读；新文件不产生空备份。"""
    d = _ws()
    try:
        p = d / "deeparche.toml"
        p.write_text(_BASE, encoding="utf-8")
        if os.name == "posix":
            os.chmod(p, 0o640)
        m = ConfigManager(p, new_mode=0o600)
        r = m.write_sections({"demo": {"demo_key": "large"}})
        assert r["verified"] is True, r
        assert r["backup"], "已有文件应先备份"
        assert r["readback"]["demo"]["demo_key"] == "large", r
        if os.name == "posix":
            assert stat.S_IMODE(p.stat().st_mode) == 0o640, "preserve 失败"

        new = d / "new.toml"
        m2 = ConfigManager(new, new_mode=0o600)
        r2 = m2.write_sections({"demo": {"demo_key": "small"}})
        assert r2["backup"] is None, "新文件不应有空备份"
        assert r2["verified"] is True, r2
        if os.name == "posix":
            assert stat.S_IMODE(new.stat().st_mode) == 0o600, "new_mode 失败"
        print("✅ C9 write_sections 备份/回读 + 新文件空备份 + mode 策略")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c7_noop_write_no_backup():
    """C7：同值 set / 缺失 unset / 空 sections 均不产生备份。"""
    d = _ws()
    try:
        p = d / "deeparche.toml"
        p.write_text(_BASE, encoding="utf-8")
        m = ConfigManager(p)
        r1 = m.set("demo.demo_key", "same")
        assert r1["changed"] is True and r1["backup"], r1
        bdir = p.parent / "config_backup" / "deeparche"
        before = sorted(bdir.glob("*.bak.*")) if bdir.is_dir() else []
        r2 = m.set("demo.demo_key", "same")
        assert r2["changed"] is False and r2["backup"] is None, r2
        after = sorted(bdir.glob("*.bak.*")) if bdir.is_dir() else []
        assert len(after) == len(before), (before, after)

        r3 = m.unset("demo.not_present")
        assert r3["changed"] is False and r3["backup"] is None, r3
        r4 = m.write_sections({})
        assert r4["changed"] is False and r4["backup"] is None, r4
        print("✅ C7：同值/缺失/空段均无操作、不产生备份")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c7_key_path_and_missing():
    d = _ws()
    try:
        p = d / "deeparche.toml"
        p.write_text(_BASE, encoding="utf-8")
        m = ConfigManager(p)
        assert m.get("model_calls.reviewer.provider") == "x"
        assert m.get("nope.nothing", default="d") == "d"
        assert m.keys("demo") == ["demo_key", "unknown_key"]
        print("✅ C7 键路径寻址 / 缺失默认 / 节内键枚举")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c18_backups_cursor_paging():
    """C18：config backups 稳定排序/游标分页/空/边界/非法 cursor·limit。"""
    from deeparche.product.orch.session_service import (
        cursor_scope, encode_page_cursor)

    d = _ws()
    try:
        p = d / "deeparche.toml"
        p.write_text(_BASE, encoding="utf-8")
        m = ConfigManager(p)
        assert m.backups() == {"items": [], "next_cursor": None,
                               "has_more": False}, "不存在目录应为空页"
        for bad_cursor in ("", "bogus", 123):
            try:
                m.backups(cursor=bad_cursor)
                raise AssertionError(f"非法 cursor 应拒绝: {bad_cursor!r}")
            except ValueError:
                pass

        bdir = backup_path(p).parent
        bdir.mkdir(parents=True, exist_ok=True)
        assert m.backups() == {"items": [], "next_cursor": None,
                               "has_more": False}, "空目录应为空页"
        spec = [("b0", 100.0), ("b1", 200.0), ("b2", 200.0), ("b3", 150.0),
                ("b4", 300.0), ("b5", 50.0), ("b6", 250.0)]
        for index, (stem, mtime) in enumerate(spec):
            f = bdir / f"deeparche.toml.bak.{stem}"
            f.write_bytes(b"x" * (index + 1))
            os.utime(f, (mtime, mtime))
        files_before = {
            item.name: (item.stat().st_mtime_ns, item.stat().st_size)
            for item in bdir.iterdir()}

        expected = ["b4", "b6", "b2", "b1", "b3", "b0", "b5"]
        full = m.backups(limit=50)
        assert set(full) == {"items", "next_cursor", "has_more"}, full
        assert full["has_more"] is False and full["next_cursor"] is None
        assert [item["name"].rsplit(".", 1)[-1]
                for item in full["items"]] == expected, full
        assert all(set(item) == {"name", "mtime", "size"}
                   for item in full["items"]), full
        assert all(not pathlib.Path(item["name"]).is_absolute()
                   for item in full["items"])
        assert full["items"] == sorted(
            full["items"], key=lambda item: (item["mtime"], item["name"]),
            reverse=True), "稳定排序=(mtime,name) 倒序"
        assert full["items"][2]["name"].endswith("b2") and \
            full["items"][3]["name"].endswith("b1"), \
            "同 mtime 必须按唯一备份名倒序 tie-break"

        # limit=2 多页：无重复/漏项且游标只在 has_more 时给出。
        pages: list[str] = []
        page_sizes: list[int] = []
        cursor = None
        while True:
            page = m.backups(limit=2, cursor=cursor)
            page_sizes.append(len(page["items"]))
            pages.extend(item["name"].rsplit(".", 1)[-1]
                         for item in page["items"])
            if not page["has_more"]:
                assert page["next_cursor"] is None
                break
            assert page["next_cursor"]
            cursor = page["next_cursor"]
        assert pages == expected, pages
        assert page_sizes == [2, 2, 2, 1], page_sizes
        assert len(set(pages)) == len(expected)

        # 边界：恰好一页无 has_more；少一条有下一页。
        exact = m.backups(limit=len(expected))
        assert exact["has_more"] is False and exact["next_cursor"] is None
        short = m.backups(limit=len(expected) - 1)
        assert short["has_more"] is True and short["next_cursor"]

        for bad_limit in (0, -1, 501, True, False, "2", 2.0):
            try:
                m.backups(limit=bad_limit)
                raise AssertionError(f"非法 limit 应拒绝: {bad_limit!r}")
            except ValueError:
                pass

        scope = cursor_scope(str(bdir))
        bad_cursors = [
            "not-a-cursor",
            encode_page_cursor({"v": 1, "kind": "session_list",
                                "scope": scope, "k": [1.0, "b1"]}),
            encode_page_cursor({"v": 1, "kind": "config_backups",
                                "scope": "other-workspace",
                                "k": [1.0, "b1"]}),
            encode_page_cursor({"v": 1, "kind": "config_backups",
                                "scope": scope, "k": [1.0]}),
            encode_page_cursor({"v": 1, "kind": "config_backups",
                                "scope": scope, "k": ["x", "b1"]}),
            encode_page_cursor({"v": 1, "kind": "config_backups",
                                "scope": scope, "k": [True, "b1"]}),
            encode_page_cursor({"v": 1, "kind": "config_backups",
                                "scope": scope, "k": [1.0, ""]}),
        ]
        for bad_cursor in bad_cursors:
            try:
                m.backups(cursor=bad_cursor)
                raise AssertionError(f"非法 cursor 应拒绝: {bad_cursor!r}")
            except ValueError:
                pass

        # 其他类型/目标的 cursor 不适用于当前备份目录。
        p_perm = d / "permissions.toml"
        p_perm.write_text("[approval]\ntool_confirmation = true\n", encoding="utf-8")
        m_perm = ConfigManager(p_perm, kind="permissions")
        pdir = backup_path(p_perm, kind="permissions").parent
        pdir.mkdir(parents=True, exist_ok=True)
        for stem, mtime in (("p0", 10.0), ("p1", 20.0)):
            f = pdir / f"permissions.toml.bak.{stem}"
            f.write_text("x", encoding="utf-8")
            os.utime(f, (mtime, mtime))
        perm_cursor = m_perm.backups(limit=1)["next_cursor"]
        assert perm_cursor
        try:
            m.backups(cursor=perm_cursor)
            raise AssertionError("其他配置目标的 cursor 应拒绝")
        except ValueError:
            pass

        files_after = {
            item.name: (item.stat().st_mtime_ns, item.stat().st_size)
            for item in bdir.iterdir()}
        assert files_before == files_after, "分页读取不得改动备份文件"

        # 默认 limit=50：52 个备份首页 50 条 + has_more，下一页 2 条收尾。
        p_big = d / "other.toml"
        m_big = ConfigManager(p_big, kind="other")
        big_dir = backup_path(p_big, kind="other").parent
        big_dir.mkdir(parents=True, exist_ok=True)
        for i in range(52):
            f = big_dir / f"other.toml.bak.{i:02d}"
            f.write_text("x", encoding="utf-8")
            os.utime(f, (1000.0 + i, 1000.0 + i))
        first = m_big.backups()
        assert len(first["items"]) == 50, len(first["items"])
        assert first["has_more"] is True and first["next_cursor"]
        rest = m_big.backups(cursor=first["next_cursor"])
        assert len(rest["items"]) == 2 and rest["has_more"] is False
        assert rest["next_cursor"] is None
        got_names = [item["name"] for item in first["items"]]
        got_names += [item["name"] for item in rest["items"]]
        assert len(got_names) == 52 and len(set(got_names)) == 52
        assert got_names == [f"other.toml.bak.{i:02d}"
                             for i in range(51, -1, -1)], got_names[:3]
        print("✅ C18 backups 游标分页（排序/同 mtime tie-break/多页无重复漏项/"
              "空/边界/非法 limit·cursor/只读）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_c17_display_page_keys_roundtrip():
    """展示页新键：ConfigManager 写入后可由会话解析器读回。"""
    from deeparche.product.orch.config import resolve_session_config

    d = _ws()
    try:
        p = d / "deeparche.toml"
        p.write_text("[display]\nverbose = false\n", encoding="utf-8")
        m = ConfigManager(p)
        assert m.set("display.event_page_size", 55)["verified"] is True
        assert m.set("display.event_page_cache_pages", 7)["verified"] is True
        data = tomllib.loads(p.read_text(encoding="utf-8"))
        assert data["display"]["event_page_size"] == 55, data
        assert data["display"]["event_page_cache_pages"] == 7, data
        s = resolve_session_config(data)
        assert s.display_event_page_size == 55
        assert s.display_event_page_cache_pages == 7
        assert m.get("display.event_page_size") == 55
        assert m.get("display.event_page_cache_pages") == 7
        print("✅ C17 [display] 页大小/缓存写回并读回")
    finally:
        shutil.rmtree(d, ignore_errors=True)


if __name__ == "__main__":
    tests = [test_c1_backup_naming, test_c2_set_preserves_and_verifies,
             test_c3_unset_only_that_key, test_c4_new_file_no_empty_backup,
             test_c20_unset_preserves_newline_bytes_mode_backup_restore,
             test_c5_invalid_toml_refused, test_c6_restore_and_pre_backup,
             test_c10_restore_rejects_outside_backup,
             test_c11_restore_rejects_nested_or_traversal,
             test_c12_restore_rejects_invalid_toml,
             test_c13_restore_valid_verified,
             test_c19_restore_preserves_newline_and_bytes,
             test_c8_set_unset_restore_preserve_mode,
             test_c9_write_sections_backup_and_verify,
             test_c14_explicit_empty_list_roundtrip,
             test_c18_backups_cursor_paging,
             test_c17_display_page_keys_roundtrip,
             test_c7_noop_write_no_backup,
             test_c7_key_path_and_missing]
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
        print(f"\n配置管理器测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n配置管理器测试全部通过 ✅（{len(tests)} 项）")
