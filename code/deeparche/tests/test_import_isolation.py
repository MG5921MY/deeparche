"""导入隔离守卫（A′1 2026-09-12 底座卓越——惰性导出回归）。

验证（子进程——隔离导入副作用）：
1. `import deeparche.core` 不加载产品层与重依赖（mcp/pydantic/rich）
2. `import deeparche.orch` 不加载产品层
3. 惰性导出可用（`from deeparche import Agent` 触发加载且值正确）
4. `_LAZY` 表与 `TYPE_CHECKING` 段一致（AST 校验——防漏改）
"""

import ast
import json
import subprocess
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

_INIT = code_dir / "deeparche" / "__init__.py"

_PROBE = r'''
import json
import sys
{stmt}
mods = list(sys.modules)
result = {{
    "product": any(m.startswith("deeparche.product") for m in mods),
    "builtin": any(m.startswith("deeparche.builtin") for m in mods),
    "mcp": "mcp" in sys.modules,
    "pydantic": "pydantic" in sys.modules,
    "rich": "rich" in sys.modules,
    "layers": sorted({{m.split(".")[1] for m in mods
                       if m.startswith("deeparche.") and m.count(".") >= 1}}),
}}
print(json.dumps(result))
'''


def _probe(stmt: str) -> dict:
    import os
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    from deeparche.core.environment import NO_WINDOW_FLAGS
    out = subprocess.run(
        [sys.executable, "-c", _PROBE.format(stmt=stmt)],
        capture_output=True, text=True, cwd=str(code_dir), env=env,
        creationflags=NO_WINDOW_FLAGS)
    assert out.returncode == 0, out.stderr[-500:]
    return json.loads(out.stdout.strip().splitlines()[-1])


def test_core_import_isolation():
    """import deeparche.core —— 只加载 core（+ 顶层模块本身）。"""
    data = _probe("import deeparche.core")
    assert not data["product"], f"core 导入连带产品层: {data['layers']}"
    assert not data["mcp"], "core 导入连带 mcp"
    assert not data["rich"], "core 导入连带 rich"
    assert data["layers"] == ["core"], f"应只加载 core: {data['layers']}"
    print(f"✅ import deeparche.core 隔离（层: {data['layers']}——无产品/重依赖）")


def test_orch_import_isolation():
    """import deeparche.orch —— core/llm/orch，不加载产品层。"""
    data = _probe("import deeparche.orch")
    assert not data["product"], f"orch 导入连带产品层: {data['layers']}"
    assert not data["mcp"], "orch 导入连带 mcp（内置 MCP 管理器属 builtin）"
    assert "orch" in data["layers"] and "core" in data["layers"]
    print(f"✅ import deeparche.orch 隔离（层: {data['layers']}）")


def test_lazy_exports_work():
    """惰性导出：访问即加载且值正确；dir() 含未访问名称。"""
    src = (
        "import deeparche\n"
        "assert deeparche.__version__\n"
        "assert 'Agent' in dir(deeparche), '未访问名称应在 dir()'\n"
        "assert 'Agent' not in deeparche.__dict__, '访问前不应在 __dict__'\n"
        "from deeparche import Agent, build_agent, StreamEvent\n"
        "import deeparche.product.agent as pa\n"
        "assert Agent is pa.Agent, '惰性导出值应一致'\n"
        "assert build_agent.__name__ == 'build_agent'\n"
        "assert StreamEvent.__name__ == 'StreamEvent'\n"
        "print('lazy ok')\n"
    )
    import os
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    from deeparche.core.environment import NO_WINDOW_FLAGS
    out = subprocess.run([sys.executable, "-c", src],
                         capture_output=True, text=True,
                         cwd=str(code_dir), env=env,
                         creationflags=NO_WINDOW_FLAGS)
    assert out.returncode == 0, out.stderr[-500:]
    assert "lazy ok" in out.stdout
    print("✅ 惰性导出可用（dir/__dict__/取值一致）")


def test_lazy_table_matches_type_checking():
    """_LAZY 与 TYPE_CHECKING 段的名称集合一致（AST 校验——防漏改）。"""
    tree = ast.parse(_INIT.read_text(encoding="utf-8"))
    lazy_names: set[str] = set()
    tc_names: set[str] = set()
    for node in ast.walk(tree):
        target_name = None
        value = None
        if isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
            target_name, value = node.target.id, node.value
        elif isinstance(node, ast.Assign):
            names = [t.id for t in node.targets if isinstance(t, ast.Name)]
            target_name, value = (names[0] if names else None), node.value
        if target_name == "_LAZY" and isinstance(value, ast.Dict):
            for key in value.keys:
                lazy_names.add(key.value)
        if isinstance(node, ast.If) and isinstance(node.test, ast.Name) \
                and node.test.id == "TYPE_CHECKING":
            for child in ast.walk(node):
                if isinstance(child, ast.ImportFrom):
                    for alias in child.names:
                        tc_names.add(alias.asname or alias.name)
    assert lazy_names, "未找到 _LAZY 表"
    missing = lazy_names - tc_names
    extra = tc_names - lazy_names
    assert not missing, f"TYPE_CHECKING 缺: {sorted(missing)}"
    assert not extra, f"TYPE_CHECKING 多: {sorted(extra)}"
    print(f"✅ _LAZY 与 TYPE_CHECKING 一致（{len(lazy_names)} 名称）")


if __name__ == "__main__":
    tests = [
        test_core_import_isolation,
        test_orch_import_isolation,
        test_lazy_exports_work,
        test_lazy_table_matches_type_checking,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\n导入隔离测试: {len(tests) - failed}/{len(tests)} 通过")
        sys.exit(1)
    print(f"\n导入隔离测试全部通过 ✅（{len(tests)} 项）")
