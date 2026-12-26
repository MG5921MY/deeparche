#!/usr/bin/env python3
"""config_write 测试（2026-09-30）——配置写回必须**不破坏用户配置**。

为什么必须机械钉住：
- 它是「审批模式落盘」「设置界面落盘」的唯一写入口（路径单一）；
- 写坏配置的代价极高（用户配置不可读 → 启动失败），所以每条不变量都要红/绿明确：
  I1 保留注释/未知键/键序（只动目标键行）
  I2 幂等（重复写同值不产生新行）
  I3 换行风格继承（CRLF 文件不被改写成 LF）
  I4 非法 TOML **拒写**（文件字节不变）
  I5 新建节/新建键的位置正确且 TOML 仍合法
  I6 值渲染（bool 小写 / 中文不转义 / 字符串转义）

运行：python tests/test_config_write.py
"""

import ast
import os
import shutil
import stat
import sys
import tempfile
import time
from pathlib import Path

import tomllib

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.product.orch.config_write import (
    ConfigWriteError,
    atomic_write_text,
    parse_toml_literal,
    render_toml_value,
    upsert_toml_keys,
)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401

SAMPLE = """# 顶层注释（必须保留）
[approval]
# 审批段注释
tool_confirmation = true  # 行内注释
mode = "manual"         # 未知键（必须保留）

[model_calls.reviewer]
enabled = false

[other]
x = 1
"""


def _ws() -> Path:
    d = Path(tempfile.mkdtemp(prefix="cfgwrite_"))
    return d


def test_preserves_comments_unknown_keys_order():
    """I1：只动目标键行——注释/未知键/键序逐字保留。"""
    d = _ws()
    try:
        p = d / "deeparche.toml"
        p.write_bytes(SAMPLE.replace("\n", "\r\n").encode("utf-8"))
        upsert_toml_keys(p, {"approval": {"tool_confirmation": False}})
        out = p.read_bytes().decode("utf-8")
        assert "# 顶层注释（必须保留）" in out, "顶层注释被破坏"
        assert "# 审批段注释" in out, "段注释被破坏"
        assert 'mode = "manual"' in out, "未知键被破坏"
        assert "tool_confirmation = false" in out, "目标键未更新"
        t = tomllib.loads(out.replace("\r\n", "\n"))   # tomllib.loads 只吃 \n
        assert t["approval"]["tool_confirmation"] is False and t["approval"]["mode"] == "manual"
        assert t["model_calls"]["reviewer"]["enabled"] is False and t["other"]["x"] == 1
        # 键序：approval 段内 tool_confirmation 仍在 mode 之前
        seg = out.split("[approval]", 1)[1].split("[model_calls.reviewer]", 1)[0]
        assert seg.index("tool_confirmation") < seg.index("mode"), "键序被改变"
        print("✅ I1 保留注释/未知键/键序")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_idempotent():
    """I2：重复写同值不产生新行（幂等）。"""
    d = _ws()
    try:
        p = d / "a.toml"
        p.write_bytes(SAMPLE.replace("\n", "\r\n").encode("utf-8"))
        a = upsert_toml_keys(p, {"approval": {"tool_confirmation": False}})
        b = upsert_toml_keys(p, {"approval": {"tool_confirmation": False}})
        assert a.replace("\r\n", "\n") == b.replace("\r\n", "\n"), "非幂等"
        assert b.count("tool_confirmation = false") == 1, \
            f"重复写出新行: {b.count('tool_confirmation = false')}"
        print("✅ I2 幂等")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_newline_style_inherited():
    """I3：CRLF 文件写回后仍是 CRLF（实测两种风格并存，不能统一）。"""
    d = _ws()
    try:
        p = d / "crlf.toml"
        p.write_bytes(SAMPLE.replace("\n", "\r\n").encode("utf-8"))
        upsert_toml_keys(p, {"approval": {"tool_confirmation": False}})
        raw = p.read_bytes()
        assert b"\r\n" in raw and raw.count(b"\n") == raw.count(b"\r\n"), \
            "CRLF 被改写为 LF"
        p2 = d / "lf.toml"
        p2.write_bytes(SAMPLE.encode("utf-8"))
        upsert_toml_keys(p2, {"approval": {"tool_confirmation": False}})
        assert b"\r" not in p2.read_bytes(), "LF 被改写为 CRLF"
        print("✅ I3 换行风格继承（CRLF/LF 各自保持）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_invalid_toml_refuses_write():
    """I4：非法 TOML **拒写**（文件字节不变——宁可不落盘，不破坏配置）。"""
    d = _ws()
    try:
        p = d / "bad.toml"
        p.write_bytes(b"[approval\ntool_confirmation = true\n")
        before = p.read_bytes()
        try:
            upsert_toml_keys(p, {"approval": {"tool_confirmation": False}})
            raise AssertionError("非法 TOML 竟然被写入")
        except ConfigWriteError:
            pass
        assert p.read_bytes() == before, "拒写时文件仍被改动"
        print("✅ I4 非法 TOML 拒写（文件不变）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_create_section_and_key():
    """I5：新建节/新建键位置正确且 TOML 仍合法。"""
    d = _ws()
    try:
        p = d / "new.toml"
        p.write_bytes(b"[other]\nx = 1\n")
        upsert_toml_keys(p, {"model_calls.reviewer": {"enabled": True},
                            "other": {"y": 2}})
        out = p.read_bytes().decode("utf-8")
        t = tomllib.loads(out.replace("\r\n", "\n"))   # tomllib.loads 只吃 \n
        assert t["model_calls"]["reviewer"]["enabled"] is True
        assert t["other"] == {"x": 1, "y": 2}
        print("✅ I5 新建节/键（TOML 仍合法）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_value_rendering():
    """I6：值渲染（bool 小写 / 中文不转义 / 转义 / 数组 / 内联表）。"""
    assert render_toml_value(True) == "true"
    assert render_toml_value(False) == "false"
    assert render_toml_value(3) == "3"
    assert render_toml_value("中文") == '"中文"'
    assert render_toml_value('a"b') == '"a\\"b"'
    assert render_toml_value([]) == "[]"
    assert render_toml_value(["x", 1]) == '["x", 1]'
    assert render_toml_value({"a": 1}) == "{ a = 1 }"
    assert tomllib.loads("v = " + render_toml_value(["x", 1]))["v"] == ["x", 1]

    # OUT-000309：/config set 可写回显式空数组（replace + [] round-trip）
    assert parse_toml_literal("[]") == []
    assert parse_toml_literal('["a", "b"]') == ["a", "b"]
    assert parse_toml_literal("extend") == "extend"
    assert parse_toml_literal("true") is True
    try:
        parse_toml_literal("[")
        raise AssertionError("非法数组字面量应可见报错")
    except ConfigWriteError:
        pass
    print("✅ I6 值渲染（标量/数组/内联表 + 字面量解析）")


def test_mode_policy_new_and_preserve():
    """atomic/upsert：新文件用 new_mode；已有文件 preserve；可显式覆盖。"""
    if os.name != "posix":
        print("⏭️  非 POSIX：跳过 mode 位断言（Windows 只 best-effort）")
        return
    d = _ws()
    try:
        new = d / "new.toml"
        atomic_write_text(new, "[x]\na = 1\n", new_mode=0o600)
        assert stat.S_IMODE(new.stat().st_mode) == 0o600, oct(
            stat.S_IMODE(new.stat().st_mode))

        old = d / "old.toml"
        old.write_text("[x]\na = 1\n", encoding="utf-8")
        os.chmod(old, 0o640)
        atomic_write_text(old, "[x]\na = 2\n")
        assert stat.S_IMODE(old.stat().st_mode) == 0o640, "默认应保留原 mode"
        atomic_write_text(old, "[x]\na = 3\n", new_mode=0o600,
                          preserve_mode=False)
        assert stat.S_IMODE(old.stat().st_mode) == 0o600, "显式覆盖应生效"

        up = d / "upsert.toml"
        upsert_toml_keys(up, {"x": {"a": 1}}, new_mode=0o600)
        assert stat.S_IMODE(up.stat().st_mode) == 0o600
        os.chmod(up, 0o640)
        upsert_toml_keys(up, {"x": {"a": 2}})
        assert stat.S_IMODE(up.stat().st_mode) == 0o640, "upsert 应 preserve"
        print("✅ mode 策略（新 0600 / 已有 preserve / 显式覆盖 / upsert 透传）")
    finally:
        shutil.rmtree(d, ignore_errors=True)


def test_atomic_replace_retries_on_transient_lock():
    """D20（2026-10-09）：Windows 上 `os.replace` 的**瞬时占用**（杀软/索引器/并发
    写者）此前会让整次配置写入失败（全量闸门 5 并发下实测 flake）⇒ 现有界重试。

    红/绿可证：把 `os.replace` 替身为"前两次抛 PermissionError、第三次成功"，
    断言写入**成功且内容正确**（无重试时本用例必红）。"""
    import os
    import tempfile
    from deeparche.product.orch.config_write import atomic_write_text
    with tempfile.TemporaryDirectory() as d:
        target = os.path.join(d, "out.toml")
        calls = {"n": 0}
        orig = os.replace

        def flaky(src, dst):
            calls["n"] += 1
            if calls["n"] <= 2:
                raise PermissionError("拒绝访问（模拟瞬时占用）")
            return orig(src, dst)

        os.replace = flaky
        try:
            atomic_write_text(target, "[agent]\nprovider = \"mimo\"\n")
        finally:
            os.replace = orig
        assert calls["n"] == 3, f"应重试到第 3 次成功，实际 {calls['n']}"
        with open(target, encoding="utf-8") as fh:
            assert "provider" in fh.read()
        # 非占用类错误**不得重试**（立即抛）
        calls["n"] = 0

        def hard_fail(src, dst):
            calls["n"] += 1
            raise OSError(28, "磁盘满")          # errno 28 = ENOSPC（非占用类）

        os.replace = hard_fail
        try:
            try:
                atomic_write_text(target, "[x]\n")
                raise AssertionError("应抛出磁盘满错误")
            except OSError:
                pass
        finally:
            os.replace = orig
        assert calls["n"] == 1, f"非占用类错误应立即抛（实际尝试 {calls['n']} 次）"
        print("✅ 原子替换：瞬时占用有界重试 + 非占用类立即抛（D20）")



def test_replace_retry_single_source():
    """`os.replace` 重试**单源在 core**（2026-10-19）——生产面不得再有裸调用。

    背景（**真实闸门实测**）：本仓曾有 7 处 `os.replace`，只有 `config_write`
    一处带重试 ⇒ 同一"Windows 瞬时占用"flake 在**审批总线**复现 3 次
    （`test_approval_relay` / `test_approval_command_confirm` /
    `test_approval_cli_bus`，`WinError 5`，单跑恒绿）。
    ⇒ 重试逻辑单源在 `core.atomic.replace_with_retry`（core 是 `orch`/`builtin`
    共同可见的唯一层——`check_dependencies` 层规则）。

    红证：把任一生产面调用点改回裸 `os.replace`，本用例必红。
    """
    from pathlib import Path

    from deeparche.core.atomic import replace_with_retry

    assert callable(replace_with_retry)
    root = Path(replace_with_retry.__code__.co_filename).resolve().parents[1]
    bad: list[str] = []
    for layer in ("core", "llm", "orch", "builtin", "product"):
        for p in sorted((root / layer).rglob("*.py")):
            if p.name == "atomic.py":
                continue                      # 单源自身
            for i, line in enumerate(p.read_text(encoding="utf-8").splitlines(), 1):
                if "os.replace(" in line:
                    bad.append(f"{p.relative_to(root)}:{i}")
    assert not bad, (
        "裸 os.replace（应走 `core.atomic.replace_with_retry`——瞬时占用会"
        f"让整次写入失败）: {bad}")
    print("✅ os.replace 重试单源（生产面零裸调用）")


_WRITE_HINTS = ("write_text", "write_bytes", "copyfile", "copy2", "open(")
_WRITER_SYMBOLS = (
    "config_write_target",
    "ConfigManager",
    "atomic_write_text",
    "upsert_toml_keys",
    "write_env_text",
)
_CONFIG_TOKENS = (".env", "deeparche.toml", "permissions.toml",
                  "agent.toml", "channels/", "display/")
_CONFIG_WRITE_ALLOW = {
    "orch/config_write.py": "唯一底层文本原子写",
    "orch/config_manager.py": "TOML 管理器备份/写入",
    "orch/env.py": ".env 统一助手",
    "orch/actions/config.py": "init 资产生成",
    "tools/packs/workspace_scaffold/entry.py": "工作区模板生成",
}


def _config_path_token(value: str) -> bool:
    s = value.replace("\\", "/")
    for token in _CONFIG_TOKENS:
        if token in ("channels/", "display/"):
            if s.startswith(token) or f"/{token}" in s:
                return True
        elif s == token or s.endswith("/" + token):
            return True
    return False


def _mentions_config_path(tree: ast.AST) -> bool:
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.FunctionDef,
                             ast.AsyncFunctionDef, ast.ClassDef)) and node.body:
            first = node.body[0]
            if (isinstance(first, ast.Expr)
                    and isinstance(first.value, ast.Constant)
                    and isinstance(first.value.value, str)):
                docstrings.add(id(first.value))
    for node in ast.walk(tree):
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in docstrings
                and _config_path_token(node.value)):
            return True
    return False


def _mentions_writer_symbols(tree: ast.AST) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                if alias.name in _WRITER_SYMBOLS:
                    found.add(alias.name)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                leaf = alias.name.rsplit(".", 1)[-1]
                if leaf in _WRITER_SYMBOLS:
                    found.add(leaf)
        elif isinstance(node, ast.Call):
            func = node.func
            name = (func.attr if isinstance(func, ast.Attribute)
                    else func.id if isinstance(func, ast.Name) else "")
            if name in _WRITER_SYMBOLS:
                found.add(name)
    return found


def _write_mode(node: ast.Call) -> str:
    if len(node.args) >= 2 and isinstance(node.args[1], ast.Constant):
        return str(node.args[1].value or "")
    for kw in node.keywords:
        if kw.arg == "mode" and isinstance(kw.value, ast.Constant):
            return str(kw.value.value or "")
    return ""


def _direct_write_hits(tree: ast.AST) -> list[tuple[int, str]]:
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        name = (func.attr if isinstance(func, ast.Attribute)
                else func.id if isinstance(func, ast.Name) else "")
        hit = ""
        if name in ("write_text", "write_bytes", "copyfile", "copy2"):
            hit = name
        elif name == "open" and any(ch in _write_mode(node) for ch in "wa"):
            hit = f"open({_write_mode(node)!r})"
        if hit:
            hits.append((node.lineno, hit))
    return hits


def _scan_config_writes(root: Path) -> dict:
    """扫描配置写候选；区分事实 / 允许 / 未审阅候选。"""
    facts: list[str] = []
    candidates: list[dict] = []
    allowed = [{"path": p, "reason": r}
               for p, r in _CONFIG_WRITE_ALLOW.items()]
    prefilter = _CONFIG_TOKENS + _WRITER_SYMBOLS
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts or path.is_symlink():
            continue
        rel = path.relative_to(root).as_posix()
        try:
            source = path.read_text(encoding="utf-8")
        except OSError:
            continue
        # 先便宜子串预筛，再 parse 候选文件；单文件只 parse 一次。
        # 第二层写调用预筛：无任何直接写调用则不可能是 candidate
        # （保留 writer 符号/配置 token 的完整语义，只减少无谓 AST 解析）。
        if not any(token in source for token in prefilter):
            continue
        if not any(hint in source for hint in _WRITE_HINTS):
            continue
        try:
            tree = ast.parse(source)
        except SyntaxError:
            continue
        has_token = _mentions_config_path(tree)
        symbols = _mentions_writer_symbols(tree)
        if not has_token and not symbols:
            continue
        for lineno, pattern in _direct_write_hits(tree):
            facts.append(f"{rel}:{lineno}: {pattern}")
            if rel in _CONFIG_WRITE_ALLOW:
                continue
            candidates.append({
                "path": rel, "line": lineno, "pattern": pattern,
                "symbols": sorted(symbols), "token": has_token,
            })
    return {"facts": facts, "candidates": candidates, "allowed": allowed}


def _format_guard_report(scan: dict) -> str:
    lines = [f"[FACT] {item}" for item in scan["facts"]]
    lines += [f"[ALLOWED] {item['path']} — {item['reason']}"
              for item in scan["allowed"]]
    lines += [
        (f"[CANDIDATE] {item['path']}:{item['line']} — {item['pattern']}；"
         f"写者符号={item['symbols'] or '无'}；路径 token={item['token']}")
        for item in scan["candidates"]
    ]
    return "\n".join(lines)


def _candidate_failure(scan: dict) -> str:
    details = "\n".join(
        (f"[CANDIDATE] {item['path']}:{item['line']} — "
         f"{item['pattern']}；写者符号={item['symbols'] or '无'}；"
         f"路径 token={item['token']}")
        for item in scan["candidates"])
    return ("未审阅候选：\n" + details +
            "\n请由审阅者确认：修复 / 加入 allowlist（附理由）")


def test_config_write_source_guard():
    """配置写盘源码守卫：真实树零未审阅候选 + 合成 static/dynamic 红绿自证。"""
    product_root = Path(code_dir) / "deeparche" / "product"
    started = time.perf_counter()
    real = _scan_config_writes(product_root)
    elapsed = time.perf_counter() - started
    assert not real["candidates"], _candidate_failure(real)
    # GitHub Actions 冷文件系统实测约 1.018s；本地约 0.25s。
    # 放宽到 2.0s 仍保留性能守卫（真实回归会显著超出）。
    assert elapsed < 2.0, f"扫描耗时 {elapsed:.3f}s 超过 2s 目标"

    with tempfile.TemporaryDirectory(prefix="cfg_guard_") as td:
        root = Path(td) / "product"
        root.mkdir()
        (root / "static_bad.py").write_text(
            "from pathlib import Path\n"
            "CONFIG_NAME = 'deeparche.toml'\n"
            "def f(p):\n"
            "    p.write_text('x')\n", encoding="utf-8")
        (root / "dynamic_bad.py").write_text(
            "from deeparche.product.orch.config import config_write_target\n"
            "def f(p):\n"
            "    config_write_target('x')\n"
            "    p.write_text('x')\n", encoding="utf-8")
        (root / "good.py").write_text(
            "from deeparche.product.orch.config import config_write_target\n"
            "from deeparche.product.orch.config_write import atomic_write_text\n"
            "def f(p):\n"
            "    config_write_target('x')\n"
            "    atomic_write_text(p, 'x')\n", encoding="utf-8")
        # 冻结 archived 不在 product 扫描面（与真实树同构）
        archived = Path(td) / "archived"
        archived.mkdir()
        (archived / "old.py").write_text(
            "from pathlib import Path\n"
            "Path('deeparche.toml').write_text('x')\n", encoding="utf-8")
        scan = _scan_config_writes(root)
        report = _format_guard_report(scan)
        assert any("static_bad.py" in item["path"] for item in scan["candidates"]), report
        assert any("dynamic_bad.py" in item["path"] for item in scan["candidates"]), report
        assert not any("good.py" in item["path"] for item in scan["candidates"]), report
        assert not any("archived" in item for item in scan["facts"]), report
        assert "[FACT]" in report and "[CANDIDATE]" in report, report
        assert all(item["reason"] for item in scan["allowed"]), scan["allowed"]
        failure = _candidate_failure(scan)
        assert "未审阅候选" in failure and "请由审阅者确认" in failure, failure
        for forbidden in ("代码错误", "必须修改", "违规文件"):
            assert forbidden not in failure, failure
        assert "[ALLOWED]" in _format_guard_report(real), "真实树应输出允许清单"
    print("✅ 配置写盘守卫（真实树零未审阅 candidate / static+dynamic red / good green）")


if __name__ == "__main__":
    tests = [
        test_preserves_comments_unknown_keys_order,
        test_idempotent,
        test_newline_style_inherited,
        test_invalid_toml_refuses_write,
        test_create_section_and_key,
        test_value_rendering,
        test_mode_policy_new_and_preserve,
        test_atomic_replace_retries_on_transient_lock,
        test_replace_retry_single_source,
        test_config_write_source_guard,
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
        print(f"\nconfig_write 测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nconfig_write 测试全部通过 ✅（{len(tests)} 项）")
