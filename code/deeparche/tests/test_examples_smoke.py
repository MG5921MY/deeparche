#!/usr/bin/env python3
"""F23：examples 隔离 smoke + 静态守卫（tests/ 外部 harness）。

原则：
- `examples/**/*.py` 是公开/产品 API 的教学演示，**不**为测试改造；
- 本文件在 tests/ 内用独立 scratch 运行室启动示例；
- 真实配置/网络由用户手动启动，本测试只跑无配置 Mock / 纯本地路径；
- 真实配置专用示例（agent/subagent）在隔离目录必须**显式失败**，不得成功。

运行：python code/deeparche/tests/test_examples_smoke.py
"""

from __future__ import annotations

import ast
import os
import py_compile
import subprocess
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
sys.path.insert(0, str(Path(__file__).parent))

from deeparche.scripts import scratch as _scratch  # noqa: E402
from deeparche.tests._test_bootstrap import (  # noqa: E402
    isolate_user_config,
    scratch_path,
    setup_stdout,
)

_EXAMPLES = code_dir / "deeparche" / "examples" / "dev"
_README = code_dir / "deeparche" / "examples" / "README.md"
_PLATFORM_DIR = _EXAMPLES / "platform"
_SAFE = (
    "product/quickstart_headless.py",
    "product/quickstart_harness.py",
    "product/quickstart_resume.py",
    "platform/quickstart_kernel.py",
    "platform/quickstart_core_kb.py",
    "platform/quickstart_orchestrator.py",
    "platform/quickstart_tool_simple.py",
    "product/quickstart_tool_product.py",
    "product/quickstart_api.py",
)
_GATED = (
    "product/quickstart_agent.py",
    "product/quickstart_subagent.py",
)
_OLD_TOKENS = (
    "@playwright/mcp@0.0.38",
    "parse_failure",
    "recent:N",
    "_run_task_stateful",
    "permissions.local",
    "file_read",
    "file_write",
    "file_edit",
    "file_grep",
    "file_glob",
    "file_*",
)
_NO_WINDOW_FLAGS = 0x08000000 if os.name == "nt" else 0
_TIMEOUT = 120


def _tail(text: str, n: int = 1200) -> str:
    return text if len(text) <= n else "…" + text[-n:]


def _room(name: str):
    """独立 cwd/home/tmp；返回 (cwd, env)；cwd 中没有真实 .deeparche/.env。"""
    room = Path(scratch_path(f"examples_f23_{name}_"))
    cwd = room / "cwd"
    home = room / "home"
    tmp = room / "tmp"
    for path in (cwd, home, tmp, home / "AppData", home / "LocalAppData"):
        path.mkdir(parents=True, exist_ok=True)
    assert not (cwd / ".deeparche" / "deeparche.toml").exists()
    assert not (cwd / ".env").exists()
    assert not (home / ".deeparche" / "deeparche.toml").exists()

    env = _scratch.child_env(room, code_dir=code_dir / "deeparche",
                             repo=code_dir.parent)
    env.update({
        "HOME": str(home),
        "USERPROFILE": str(home),
        "APPDATA": str(home / "AppData"),
        "LOCALAPPDATA": str(home / "LocalAppData"),
        "TEMP": str(tmp), "TMP": str(tmp), "TMPDIR": str(tmp),
        "DACH_TEST_HOME": str(home),
        "DACH_TEST_TMP": str(tmp),
        "PYTHONUTF8": "1",
        "PYTHONIOENCODING": "utf-8",
        "DACH_ALLOW_NEWER_PY": "1",
    })
    # 无真实 key：清空 API_KEY 与所有 *_API_KEY；示例自己的 Mock 由示例内部
    # 显式设置，不依赖 ambient 环境。
    for key in list(env):
        if key == "API_KEY" or key.upper().endswith("_API_KEY"):
            env.pop(key, None)
    assert not any(k == "API_KEY" or k.upper().endswith("_API_KEY")
                   for k in env), sorted(env)
    return cwd, env


def _run(rel: str, *, arg: str | None = None):
    name = Path(rel).stem
    cwd, env = _room(name)
    cmd = [sys.executable, str(_EXAMPLES / rel)]
    if arg is not None:
        cmd.append(arg)
    proc = subprocess.run(
        cmd, cwd=cwd, env=env, capture_output=True, text=True,
        timeout=_TIMEOUT, check=False, creationflags=_NO_WINDOW_FLAGS)
    return proc, cwd


def _non_docstring_strings(tree: ast.AST):
    """模块/类/函数 docstring 之外的字符串常量（实际代码路径规则）。"""
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef,
                             ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", [])
            if (body
                    and isinstance(body[0], ast.Expr)
                    and isinstance(body[0].value, ast.Constant)
                    and isinstance(body[0].value.value, str)):
                docstrings.add(id(body[0].value))
    for node in ast.walk(tree):
        if (isinstance(node, ast.Constant) and isinstance(node.value, str)
                and id(node) not in docstrings):
            yield node


def _product_imports(tree: ast.AST):
    """`deeparche.product` 的静态 import（含 from deeparche import product）。"""
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if (alias.name == "deeparche.product"
                        or alias.name.startswith("deeparche.product.")):
                    yield node.lineno, alias.name
        elif isinstance(node, ast.ImportFrom):
            module = node.module or ""
            if (module == "deeparche.product"
                    or module.startswith("deeparche.product.")):
                yield node.lineno, module
            elif module == "deeparche" and any(
                    alias.name == "product" for alias in node.names):
                yield node.lineno, "deeparche.product"


def _private_attr_hits(tree: ast.AST) -> list[tuple[int, str]]:
    """非 self/cls 对象的私有属性访问（示例只许使用公开面）。

    `self._turn`/`cls._cache` 等示例自身内部状态放行；`mgr._private()`
    这类跨对象私有访问必须失败——它们不受示例契约保护。
    """
    hits: list[tuple[int, str]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Attribute) or not node.attr.startswith("_"):
            continue
        base = node.value
        if isinstance(base, ast.Name) and base.id in ("self", "cls"):
            continue
        hits.append((node.lineno, node.attr))
    return hits


def test_py_compile_and_static_guard():
    """全部当前示例可编译；当前 py/toml 示例无退役 token。"""
    room = Path(scratch_path("examples_f23_compile_"))
    cache = room / "pycache"
    cache.mkdir(parents=True, exist_ok=True)
    n = 0
    for src in sorted((code_dir / "deeparche" / "examples").rglob("*.py")):
        out = cache / f"{n}.pyc"
        py_compile.compile(str(src), cfile=str(out), doraise=True)
        n += 1
    assert n >= 10, f"示例 py 数量异常：{n}"

    for path in sorted((code_dir / "deeparche" / "examples").rglob("*")):
        if not path.is_file():
            continue
        if path.name == "HISTORY.md":
            continue
        if path.suffix == ".pyc" or "__pycache__" in path.parts:
            continue
        if path.suffix not in (".py", ".toml", ".md"):
            continue
        text = path.read_text(encoding="utf-8")
        for token in _OLD_TOKENS:
            assert token not in text, f"{path} 残留退役 token：{token!r}"
    print(f"✅ F23：py_compile {n} 个示例；当前 examples 无退役 token")


def test_examples_no_private_attribute_access():
    """示例只使用公开面：非 self/cls 的私有属性访问必须失败。

    正/负向自证 + 全量示例扫描：`mgr._list_persistent_subagents()` 这类
    跨对象私有调用会被捕获；`self._turn` 等示例内部状态放行。
    """
    bad = ast.parse("mgr._list_persistent_subagents()\n")
    assert _private_attr_hits(bad) == [(1, "_list_persistent_subagents")]
    ok = ast.parse(
        "class A:\n"
        "    def f(self):\n"
        "        self._turn += 1\n"
        "    @classmethod\n"
        "    def g(cls):\n"
        "        return cls._cache\n")
    assert not _private_attr_hits(ok)

    root = code_dir / "deeparche" / "examples"
    checked = 0
    for src in sorted(root.rglob("*.py")):
        tree = ast.parse(src.read_text(encoding="utf-8"), filename=str(src))
        hits = _private_attr_hits(tree)
        assert not hits, (
            f"{src.relative_to(root)} 访问非 self/cls 私有属性"
            f"（示例只许使用公开面）：{hits}")
        checked += 1
    assert checked >= 10, f"示例 py 数量异常：{checked}"
    print(f"✅ F23：{checked} 个示例仅访问公开属性"
          "（非 self/cls 私有零命中；正向样例可捕获）")


def test_readme_product_surface_guard():
    """README 层地图必须公开 product.harness 与 quickstart_harness。"""
    readme = _README.read_text(encoding="utf-8")
    assert "product.harness" in readme, "README 未声明 product.harness 公共面"
    assert "quickstart_harness.py" in readme, "README 未收录 quickstart_harness.py"
    lines = readme.splitlines()
    start = next((i for i, line in enumerate(lines)
                  if line.lstrip().startswith("公共面 =")), None)
    assert start is not None, "README 缺少“公共面 =”说明"
    block: list[str] = []
    for line in lines[start:]:
        if not line.strip():
            break
        block.append(line)
    surface = "\n".join(block)
    assert "product.harness" in surface, (
        "README 公共面说明仍只列 product + product.api，未含 product.harness")
    assert "`deeparche.product` 与 `deeparche.product.api`" not in surface, (
        "README 回退为“product + product.api”唯一公共面的旧措辞")
    print("✅ F23：README 层地图含 product.harness/quickstart_harness")


def _old_safety_read_hits(text: str) -> list[str]:
    return [tok for tok in ('toml_config.get("safety"',) if tok in text]


def test_examples_no_removed_safety_cfg_read():
    """静态守卫：examples 不读取已移除的 [safety] 配置节（safety_cfg={}）。"""
    assert _old_safety_read_hits('safety_cfg=toml_config.get("safety", {})'), \
        "负向样本未命中"
    assert not _old_safety_read_hits("safety_cfg={}"), "正向样本被误报"
    root = code_dir / "deeparche" / "examples"
    checked = 0
    for path in sorted(root.rglob("*")):
        if not path.is_file():
            continue
        if path.name == "HISTORY.md" or "__pycache__" in path.parts:
            continue
        if path.suffix not in (".py", ".toml", ".md"):
            continue
        hits = _old_safety_read_hits(path.read_text(encoding="utf-8"))
        assert not hits, (
            f"{path.relative_to(root)} 仍读取已移除 [safety]：{hits}")
        checked += 1
    assert checked >= 10, checked
    print(f"✅ F23：{checked} 个 examples 文件不读取已移除 [safety]"
          "（正负样本通过）")


def test_platform_examples_static_guard():
    """platform 组零约定：不 import product、不实际读写 .deeparche。"""
    sources = sorted(_PLATFORM_DIR.glob("*.py"))
    assert sources, "platform 示例为空"
    for path in sources:
        rel = path.relative_to(_EXAMPLES)
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imports = list(_product_imports(tree))
        assert not imports, f"{rel} 不得 import deeparche.product：{imports}"
        for node in _non_docstring_strings(tree):
            text = node.value
            assert ".deeparche" not in text, (
                f"{rel}:{node.lineno} 出现实际 .deeparche 路径"
                f"（平台组零约定；生产提示可放注释/docstring）：{text!r}")
            assert "deeparche.product" not in text, (
                f"{rel}:{node.lineno} 出现动态 product import 字符串：{text!r}")
    print(f"✅ F23：{len(sources)} 个 platform 示例无 product import / "
          ".deeparche 实读写")


def test_mock_safe_examples():
    """无配置/无 key 的示例必须 Mock/纯本地完成，不读真实配置。"""
    for rel in _SAFE:
        proc, cwd = _run(
            rel, arg="示例问题" if rel.endswith("quickstart_core_kb.py") else None)
        assert proc.returncode == 0, (
            f"{rel} 隔离目录失败 rc={proc.returncode}\n"
            f"stdout={_tail(proc.stdout)}\nstderr={_tail(proc.stderr)}")
        assert not (cwd / ".deeparche" / "deeparche.toml").exists(), rel
        if rel.endswith("quickstart_api.py"):
            blob = (proc.stdout + proc.stderr).lower()
            assert "mock" in blob, (
                f"quickstart_api 未走 Mock 路径：{_tail(proc.stdout)}"
                f"{_tail(proc.stderr)}")
    print(f"✅ F23：{len(_SAFE)} 个 Mock-safe 示例 rc=0（隔离 cwd/home/tmp）")


def test_real_config_examples_fail_without_config():
    """真实配置专用示例在隔离目录必须显式失败；不得意外成功/真实联网。"""
    hints = ("未配置任何供应商", "无实际 api key", "无 api key",
             "请设置", "provider", "无配置")
    for rel in _GATED:
        proc, cwd = _run(rel)
        blob = (proc.stdout + proc.stderr).lower()
        assert proc.returncode != 0, (
            f"{rel} 无配置却成功 rc=0：{_tail(proc.stdout)}")
        assert any(h in blob for h in hints), (
            f"{rel} 失败但无明确配置/key 提示：\n{_tail(proc.stdout)}\n"
            f"{_tail(proc.stderr)}")
        assert not (cwd / ".deeparche" / "deeparche.toml").exists(), rel
    print(f"✅ F23：{len(_GATED)} 个真实配置示例无配置时显式失败（无网络）")


if __name__ == "__main__":
    setup_stdout()
    isolate_user_config()
    test_py_compile_and_static_guard()
    test_examples_no_private_attribute_access()
    test_readme_product_surface_guard()
    test_examples_no_removed_safety_cfg_read()
    test_platform_examples_static_guard()
    test_mock_safe_examples()
    test_real_config_examples_fail_without_config()
    print("examples 隔离 smoke 全部通过 ✅")
