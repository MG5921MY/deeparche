"""自定义工具注册契约（tool.toml → 真实 loader → ToolRegistry）与示例资产守卫。

覆盖：
1. `examples/config/tool.example.toml` 存在且可被统一 loader 解析；
2. 真实 `load_manifest` + `registrar_from_pack` 注册后，Schema / Async /
   Risk / 权限 / 资源声明等 ToolDef 元数据逐项一致；
3. Fail-fast：缺 entry / entry 文件不存在 / entry 函数不存在 ⇒ 显式报错；
4. 示例脚本落点符合 `examples/dev/{platform,product}` 分类且暴露 register 契约。

运行：python tests/test_custom_tool_registration.py
"""

import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout, scratch_path  # noqa: E402

from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.product.manifest import ManifestError, load_manifest  # noqa: E402
from deeparche.product.orch.tools_loader import (  # noqa: E402
    ToolPathNotFound,
    _resolve_tool_path,
    load_tool_registrars,
    registrar_from_pack,
    resolve_tool_path,
)


def _write_pkg(root: Path, manifest: str, entry_py: str | None) -> Path:
    d = root / "pkg"
    d.mkdir(parents=True, exist_ok=True)
    (d / "tool.toml").write_text(manifest, encoding="utf-8")
    if entry_py is not None:
        (d / "entry.py").write_text(entry_py, encoding="utf-8")
    return d / "tool.toml"


ENTRY = '''\
def register(registry, *, work_dir, tools_config=None):
    @registry.register(
        name="meta_probe",
        description="元数据探针",
        parameters={
            "type": "object",
            "properties": {"x": {"type": "string"}},
            "required": ["x"],
            "additionalProperties": False,
        },
        read_only=True,
        writes_local=False,
        network_access=False,
        executes_code=False,
        risk_level="medium",
        scope="global",
        resource_args={"x": "fs"},
        permission="allow",
        background=False,
        schema_hints={"properties": {"x": {"pattern": "^a"}}},
    )
    def meta_probe(x: str) -> str:
        return f"probe:{x}:{work_dir}"
'''


def test_example_manifest_parses():
    example = (code_dir / "deeparche" / "examples" / "config"
               / "tool.example.toml")
    assert example.exists(), f"示例清单缺失: {example}"
    # 示例文件名带 `.example`（人和包内约定），loader 要求文件名=kind →
    # 复制为临时 tool.toml + 同名 entry 桩，走**真实 loader** 解析。
    root = Path(scratch_path("example_manifest_"))
    d = root / "example_tool"
    d.mkdir(parents=True, exist_ok=True)
    (d / "tool.toml").write_text(example.read_text(encoding="utf-8"),
                                 encoding="utf-8")
    (d / "entry.py").write_text(
        "def register(registry, *, work_dir, tools_config=None):\n    registry.add("
        "name='example_tool', description='x', fn=lambda name: name, "
        "read_only=True)\n", encoding="utf-8")
    path = d / "tool.toml"
    pack = load_manifest(path)
    assert pack.kind == "tool"
    assert pack.name == "example_tool"
    assert pack.description
    assert pack.entry_path is not None and pack.entry_path.name == "entry.py"
    print("✅ 示例 tool.toml 可被统一 loader 解析（name/description/entry）")


def test_metadata_consistency_and_fail_fast():
    root = Path(scratch_path("custom_tool_"))
    manifest = ('[tool]\nname = "meta_probe"\ndescription = "元数据探针"\n'
                'entry = "entry.py:register"\n')
    path = _write_pkg(root, manifest, ENTRY)
    pack = load_manifest(path)
    assert pack.name == "meta_probe" and pack.description == "元数据探针"

    reg = ToolRegistry()
    registrar_from_pack(pack)(reg, work_dir=str(root))
    td = reg.get("meta_probe")
    assert td is not None, f"未注册: {reg.names}"
    assert td.description == "元数据探针"
    # Schema（含 schema_hints 合并）
    assert td.parameters["required"] == ["x"]
    assert td.parameters["additionalProperties"] is False
    assert td.parameters["properties"]["x"]["pattern"] == "^a"
    # Async / Risk / 权限 / 资源声明
    assert td.background is False
    assert td.risk_level == "medium"
    assert td.permission == "allow"
    assert td.resource_args == {"x": "fs"}
    assert td.read_only is True and td.writes_local is False
    assert td.network_access is False and td.executes_code is False
    # 注册函数捕获装配期事实（work_dir），工具 fn 只收模型参数
    out = reg.execute("meta_probe", {"x": "abc"})
    assert out == f"probe:abc:{root}", out
    print("✅ 真实 loader 注册：Schema/Async/Risk/权限/资源元数据一致")

    # Fail-fast ①：清单缺 entry
    bad1 = _write_pkg(root / "b1", '[tool]\nname = "x"\n', None)
    try:
        load_manifest(bad1)
        assert False, "缺 entry 应 fail-fast"
    except ManifestError as exc:
        assert "entry" in str(exc), exc

    # Fail-fast ②：entry 文件不存在
    bad2 = _write_pkg(root / "b2",
                      '[tool]\nname = "x"\nentry = "missing.py:register"\n',
                      None)
    try:
        registrar_from_pack(load_manifest(bad2))
        assert False, "entry 缺失应 fail-fast"
    except ValueError as exc:
        assert "entry 文件不存在" in str(exc), exc

    # Fail-fast ③：entry 函数不存在
    bad3 = _write_pkg(root / "b3",
                      '[tool]\nname = "x"\nentry = "entry.py:register"\n',
                      "def other():\n    return None\n")
    try:
        registrar_from_pack(load_manifest(bad3))
        assert False, "entry 函数缺失应 fail-fast"
    except ValueError as exc:
        assert "register" in str(exc), exc
    print("✅ Fail-fast：缺 entry / 文件缺失 / 函数缺失均显式报错")


def test_missing_spec_skipped_with_warning():
    """OUT-000307：缺失 manifest 只警告跳过——有效 spec 继续加载。"""
    import warnings
    root = Path(scratch_path("missing_skip_"))
    manifest = ('[tool]\nname = "meta_probe"\ndescription = "元数据探针"\n'
                'entry = "entry.py:register"\n')
    _write_pkg(root, manifest, ENTRY)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        regs = load_tool_registrars(
            ["pkg/tool.toml", "ghost/tool.toml"], str(root))
    assert len(regs) == 1, f"有效 spec 应继续加载: {regs!r}"
    msgs = [str(w.message) for w in caught
            if issubclass(w.category, RuntimeWarning)]
    assert msgs, "缺失 spec 应给出 RuntimeWarning"
    assert any("已跳过不可用工具包" in m for m in msgs), msgs
    assert any(str(root) in m for m in msgs), f"warning 应含尝试位置: {msgs}"
    reg = ToolRegistry()
    regs[0](reg, work_dir=str(root))
    assert "meta_probe" in reg.names
    # 缺失 spec 不抛异常（纯缺失清单 ⇒ 空列表 + 警告）
    with warnings.catch_warnings(record=True) as caught2:
        warnings.simplefilter("always")
        assert load_tool_registrars(["ghost/tool.toml"], str(root)) == []
    assert any("已跳过不可用工具包" in str(w.message) for w in caught2)
    print("✅ 缺失 manifest：RuntimeWarning（含尝试位置）+ 有效工具继续注册")


def test_tool_path_not_found_type():
    """OUT-000307：路径缺失抛 `ToolPathNotFound`（ValueError 子类）。"""
    root = Path(scratch_path("path_type_"))
    try:
        resolve_tool_path("ghost/tool.toml", str(root))
        assert False, "缺失路径应抛 ToolPathNotFound"
    except ToolPathNotFound as exc:
        assert isinstance(exc, ValueError), "ToolPathNotFound 应是 ValueError 子类"
        assert str(root) in str(exc), f"应列出尝试位置: {exc}"
    print("✅ 缺失路径异常类型（ToolPathNotFound——ValueError 子类）")


def test_bad_manifest_still_fail_visible():
    """OUT-000307：坏 TOML / 坏 entry 仍 fail-visible（不被跳过逻辑吞掉）。"""
    root = Path(scratch_path("bad_visible_"))
    bad = root / "bad_toml"
    bad.mkdir(parents=True)
    (bad / "tool.toml").write_text("[tool\nbroken", encoding="utf-8")
    try:
        load_tool_registrars(["bad_toml/tool.toml"], str(root))
        assert False, "坏 TOML 应 fail-visible"
    except ValueError as exc:
        assert "解析失败" in str(exc), exc
    _write_pkg(root / "bad_entry",
               '[tool]\nname = "x"\nentry = "entry.py:register"\n',
               "def other():\n    return None\n")
    try:
        load_tool_registrars(["bad_entry/pkg/tool.toml"], str(root))
        assert False, "entry 函数缺失应 fail-visible"
    except ValueError as exc:
        assert "register" in str(exc), exc
    print("✅ 坏 TOML/坏 entry 仍 fail-visible（不被缺失跳过逻辑吞掉）")


def test_posix_windows_style_paths():
    """OUT-000307：POSIX 下 `\\` 相对路径可解析；绝对盘符路径按未找到。"""
    root = Path(scratch_path("posix_paths_"))
    _write_pkg(root, '[tool]\nname = "x"\nentry = "entry.py:register"\n',
               ENTRY)
    # Windows 风格相对路径（windows=False 模拟 POSIX 分支）
    resolved = _resolve_tool_path("pkg\\tool.toml", str(root), None,
                                  windows=False)
    assert resolved == root / "pkg" / "tool.toml", resolved
    # 绝对 Windows 盘符路径在 POSIX 按"未找到"——ToolPathNotFound 而非底层错误
    try:
        _resolve_tool_path("C:\\tools\\demo\\tool.toml", str(root), None,
                           windows=False)
        assert False, "绝对 Windows 路径在 POSIX 应按未找到处理"
    except ToolPathNotFound as exc:
        assert "非 Windows" in str(exc), exc
    print("✅ POSIX 路径兼容（反斜杠相对路径可解析；盘符绝对路径按未找到）")


def test_example_scripts_layout_and_contract():
    platform = (code_dir / "deeparche" / "examples" / "dev" / "platform"
                / "quickstart_tool_simple.py")
    product = (code_dir / "deeparche" / "examples" / "dev" / "product"
               / "quickstart_tool_product.py")
    assert platform.exists() and product.exists(), "示例脚本分类落点不符"
    old = code_dir / "deeparche" / "examples" / "dev"
    assert not (old / "quickstart_custom_tool_simple.py").exists()
    assert not (old / "quickstart_custom_tool_product.py").exists()
    for f in (platform, product):
        text = f.read_text(encoding="utf-8")
        assert "def register(registry, *, work_dir, tools_config=None)" in text, f"{f.name} 缺注册契约"
        assert "ToolRegistry" in text, f"{f.name} 未用内核注册表"
    print("✅ Examples 分类规范 + 内外同源 register 契约")


if __name__ == "__main__":
    setup_stdout()
    tests = [test_example_manifest_parses,
             test_metadata_consistency_and_fail_fast,
             test_missing_spec_skipped_with_warning,
             test_tool_path_not_found_type,
             test_bad_manifest_still_fail_visible,
             test_posix_windows_style_paths,
             test_example_scripts_layout_and_contract]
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
        print(f"\n自定义工具注册测试: {len(tests)-failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n自定义工具注册测试全部通过 ✅（{len(tests)} 项）")
