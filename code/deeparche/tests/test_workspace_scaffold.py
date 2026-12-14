#!/usr/bin/env python3
"""workspace_scaffold 产品包测试（2026-09-18——批 B 验收）。

覆盖：
1. 默认参数生成成功（defaults.toml 单源；含 .env.example 点文件）；
2. 目标已存在 + overwrite=false → 拒绝（可见原因）；不写任何文件；
3. overwrite=true → 覆盖 + 「已覆盖」警示；未清理的其他文件保留；
4. [tools] product_packs=false → 工具不注册；pack enabled=false → 跳过；
5. name≡目录名 校验（显式不一致 → fail-visible）；
6. 模板 import 仅契约面（无 product 内部模块；平台面命中契约允许清单）；
7. 生成物语法/装配级通过（无 Key：main_agent 给出清晰提示并 rc=2）；
8. docs_only 仅 README；vendor 复制约定子集 + VENDOR_NOTES + 结果截断；
9. path 缺省/相对锚定装配期 work_dir，显式绝对 path 覆盖，cwd 零写入。

运行：python tests/test_workspace_scaffold.py
"""

import os
import stat
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.product.tools import registry as reg_mod  # noqa: E402

PACK = Path(reg_mod.PACKS_DIR) / "workspace_scaffold"
EXPECTED_FILES = {
    ".deeparche/.env.example", ".deeparche/deeparche.toml",
    "main_agent.py", "main_orch.py", "README.md", "requirements.txt",
}


class _InTempDir:
    """临时目录 + chdir（旧用例的 cwd 与 work_dir 同址；新路径用例另行隔离）。"""

    def __enter__(self):
        self._old = Path.cwd()
        # resolve：Windows mkdtemp 可能返回 8.3 短路径（Windows 8.3 短路径）——
        # 工具侧统一 resolve 展开——测试基准取其长形态保持一致
        self.dir = Path(tempfile.mkdtemp(prefix="ws_scaffold_")).resolve()
        os.chdir(self.dir)
        return self.dir

    def __exit__(self, *exc):
        os.chdir(self._old)
        return False


def _registered(cfg: dict | None = None) -> ToolRegistry:
    return _registered_at(Path.cwd(), cfg)


def _registered_at(work_dir: Path, cfg: dict | None = None) -> ToolRegistry:
    reg = ToolRegistry()
    reg_mod.register_product_tools(reg, work_dir=str(work_dir),
                                   tools_config=cfg or {})
    return reg


def test_default_generation():
    """默认参数生成成功（defaults.toml 单源——名字/模式/骨架/覆盖）。"""
    defaults = tomllib.loads((PACK / "defaults.toml").read_text(encoding="utf-8"))
    assert defaults["name"] == "deeparche_workspace"
    assert defaults["mode"] == "library" and defaults["scaffold"] == "minimal"
    assert defaults["overwrite"] is False

    with _InTempDir() as work:
        reg = _registered()
        assert "workspace_scaffold" in reg.names
        fn = reg._tools["workspace_scaffold"].fn
        out = fn()  # 全默认（不得在调用处重复默认）
        target = work / defaults["name"]
        assert target.is_dir(), out
        got = {p.relative_to(target).as_posix() for p in target.rglob("*")
               if p.is_file()}
        assert got == EXPECTED_FILES, got
        assert str(target.resolve()) in out and "说明书（MANUAL.md）" in out
        # schema 描述来自 tool.toml（单源）且嵌入默认名（不硬编码多处）
        desc = reg._tools["workspace_scaffold"].description
        manifest = tomllib.loads((PACK / "tool.toml").read_text(encoding="utf-8"))
        assert desc == manifest["tool"]["description"].strip()
        assert defaults["name"] in reg._tools["workspace_scaffold"].parameters[
            "properties"]["name"]["description"]
        if os.name == "posix":
            deep = target / ".deeparche" / "deeparche.toml"
            assert stat.S_IMODE(deep.stat().st_mode) == 0o600, "deeparche 应 0600"
            for rel in ("README.md", "requirements.txt",
                        ".deeparche/.env.example"):
                mode = stat.S_IMODE((target / rel).stat().st_mode)
                assert mode == 0o644, f"{rel} 应 0644，实际 {oct(mode)}"
    print("✅ 默认生成（defaults.toml 单源 + 6 文件含点文件 + 描述单源 + mode）")


def test_path_uses_work_dir_not_cwd():
    """OUT-000118：缺省/相对 path 都锚定装配期 work_dir；cwd 不被写入。"""
    root = Path(tempfile.mkdtemp(prefix="ws_path_")).resolve()
    work = root / "work"
    cwd = root / "cwd"
    abs_parent = root / "abs_parent"
    for p in (work, cwd, abs_parent):
        p.mkdir()
    old_cwd = Path.cwd()
    os.chdir(cwd)
    try:
        fn = _registered_at(work)._tools["workspace_scaffold"].fn

        # 1. 无 path → work_dir/name（不是 cwd/name）
        out = fn(name="default_probe")
        assert (work / "default_probe").is_dir(), out
        assert not (cwd / "default_probe").exists(), "默认落了 cwd"

        # 2. 相对 path → work_dir/<path>/name（不是 cwd/<path>）
        (work / "sub").mkdir()
        out = fn(name="rel_probe", path="sub")
        assert (work / "sub" / "rel_probe").is_dir(), out
        assert not (cwd / "sub").exists(), "相对 path 落了 cwd"

        # 3. 绝对 path → 原样使用
        out = fn(name="abs_probe", path=str(abs_parent))
        assert (abs_parent / "abs_probe").is_dir(), out

        # 4. 已存在 + overwrite=false → 拒绝，不写 cwd
        out = fn(name="default_probe")
        assert "错误" in out and "已存在" in out, out
        assert sorted(p.name for p in cwd.iterdir()) == [], "cwd 被写入"

        print("✅ path 缺省/相对锚定 work_dir · 绝对覆盖 · cwd 零写入")
    finally:
        os.chdir(old_cwd)


def test_generated_config_is_loadable_and_callback_arity_matches():
    """生成物的配置**真的能被加载** + 入口契约与运行时一致（本轮审计的核心盲区）。

    为什么必须有（2026-10-11 审计）：本套此前只断言 rc=2（拒绝覆盖），**从未断言
    "生成的配置能被加载"** ⇒ 模板按旧的根级布局生成、审批回调单参，半年无人发现
    （生成物读不到自己的配置；单参回调被运行时 `except` 静默兜成 deny）。
    """
    import ast

    from deeparche.product.orch.config import load_config, resolve_config_source

    with _InTempDir() as work:
        reg = _registered()
        fn = reg._tools["workspace_scaffold"].fn
        out = fn(name="cfg_probe")
        target = work / "cfg_probe"
        # ① 落点 = 配置来源层（.deeparche/）——放项目根不会被读取
        assert (target / ".deeparche" / "deeparche.toml").is_file(), out
        src = resolve_config_source(str(target))
        assert src.layer == "local", (src, out[:200])
        # ② 加载读到的就是模板里写的 provider（不是用户级/内置默认）
        cfg = load_config(str(target))
        assert (cfg.get("agent") or {}).get("provider") == "deepseek", cfg.get("agent")
        assert "deepseek" in (cfg.get("providers") or {}), cfg.get("providers")
        # ③ 两个入口可编译（语法/契约级）
        for name in ("main_agent.py", "main_orch.py"):
            ast.parse((target / name).read_text(encoding="utf-8"))
        # ④ 审批回调**形参数 == 运行时契约实参个数**（ApprovalInfo 单参——
        #    陈旧五参会被静默兜成 deny）
        tmpl = ast.parse((target / "main_agent.py").read_text(encoding="utf-8"))
        arity = next((len(n.args.args) for n in ast.walk(tmpl)
                      if isinstance(n, ast.FunctionDef) and n.name == "_auto_approve"),
                     None)
        rt_src = (PACK.parents[2] / "api" / "runtime.py").read_text(encoding="utf-8")
        cb_arity = next((len(n.args) for n in ast.walk(ast.parse(rt_src))
                         if isinstance(n, ast.Call)
                         and getattr(n.func, "id", None) == "cb"), None)
        assert arity is not None, "模板应提供具名审批回调（_auto_approve）"
        assert arity == cb_arity == 1, (arity, cb_arity)
        print("✅ 生成物：配置可加载（来源层）+ 入口可编译 + 回调单参与运行时一致")


def test_existing_refused_then_overwrite():
    """overwrite 硬规则：默认拒绝（可见原因）；显式覆盖有警示。"""
    with _InTempDir() as work:
        fn = _registered()._tools["workspace_scaffold"].fn
        target = work / "deeparche_workspace"
        target.mkdir()
        (target / "keep.txt").write_text("existing", encoding="utf-8")
        old_cfg = target / ".deeparche" / "deeparche.toml"
        old_cfg.parent.mkdir()
        old_cfg.write_text("# old\n", encoding="utf-8")

        out = fn()  # 默认不覆盖
        assert ("错误" in out and "overwrite" in out
                and str(target.resolve()) in out), out
        assert not (target / "README.md").exists(), "拒绝时不得写任何模板文件"

        out2 = fn(overwrite=True)
        assert out2.splitlines()[0].startswith("⚠ 已覆盖"), out2
        assert (target / "README.md").is_file()
        assert (target / "keep.txt").read_text(encoding="utf-8") == "existing", \
            "覆盖仅写同名模板文件——不得清理其他文件"
        assert list((target / ".deeparche" / "config_backup").rglob("*.bak.*")), \
            "overwrite 覆盖配置前应备份"
    print("✅ 覆盖规则（默认拒绝不落盘 / overwrite=true 警示 + 保留他人文件 + 配置备份）")


def test_name_and_path_validation():
    """name 纯目录名 / path 须存在——非法即拒绝（可见原因）。"""
    with _InTempDir() as work:
        fn = _registered()._tools["workspace_scaffold"].fn
        # 空串 = 未提供（回退默认——工具调用语义）；路径成分/保留名必须拒绝
        for bad in ("a/b", "..", "a\\b", ".hidden"):
            out = fn(name=bad)
            assert out.startswith("错误"), (bad, out)
        out2 = fn(path=str(work / "not_exist_parent"))
        assert out2.startswith("错误") and "父路径" in out2, out2
        # 合法：~ 展开与不存在目录的父链不静默创建
        out3 = fn(path=str(work), name="ok_ws")
        assert "✅ 工作区已创建" in out3
        assert (work / "ok_ws" / "README.md").is_file()
    print("✅ name/path 校验（路径成分拒绝；父路径必须存在）")


def test_product_packs_gate_and_enabled():
    """总闸 product_packs=false → 不注册；pack enabled=false → 跳过该包。"""
    with _InTempDir():
        reg_off = _registered({"product_packs": False})
        assert "workspace_scaffold" not in reg_off.names, "总闸关闭仍注册"
        reg_on = _registered({})
        assert "workspace_scaffold" in reg_on.names

    # enabled=false / name 不一致——用临时 packs 目录（monkeypatch PACKS_DIR）
    with _InTempDir() as work:
        packs = work / "packs_fixture"
        for dirname, enabled in (("pack_on", True), ("pack_off", False)):
            d = packs / dirname
            d.mkdir(parents=True)
            (d / "tool.toml").write_text(
                f'[tool]\nname = "{dirname}"\ntools = ["{dirname}_tool"]\ncommands = []\nconfig_requires = []\nentry = "entry.py:register"\n'
                f"enabled = {str(enabled).lower()}\n", encoding="utf-8")
            (d / "entry.py").write_text(
                "def register(registry, *, work_dir, tools_config=None):\n"
                f"    registry.add(name='{dirname}_tool', description='x',\n"
                "                 parameters={'type': 'object', 'properties': {}},\n"
                "                 fn=lambda: 'ok')\n", encoding="utf-8")
        old = reg_mod.PACKS_DIR
        try:
            reg_mod.PACKS_DIR = packs
            reg = _registered({})
            assert "pack_on_tool" in reg.names, "启用包应注册"
            assert "pack_off_tool" not in reg.names, "enabled=false 应跳过"

            # name 显式不一致 → fail-visible
            bad = packs / "pack_bad"
            bad.mkdir()
            (bad / "tool.toml").write_text(
                '[tool]\nname = "别处名字"\nentry = "entry.py:register"\n',
                encoding="utf-8")
            (bad / "entry.py").write_text(
                "def register(registry, *, work_dir, tools_config=None):\n    pass\n", encoding="utf-8")
            try:
                _registered({})
                assert False, "name 与目录名不一致应失败"
            except ValueError as exc:
                assert "必须等于目录名" in str(exc), exc
        finally:
            reg_mod.PACKS_DIR = old
    print("✅ 总闸/enabled/name≡目录（fail-visible）")


def test_templates_contract_only_and_compile():
    """模板只 import 契约面；生成物语法通过；无 Key 时入口给出清晰提示。"""
    # 1) import 面：product 内部禁止；平台面须命中契约允许清单
    import importlib.util
    checker_path = code_dir / "deeparche" / "scripts" / "check_dependencies.py"
    spec = importlib.util.spec_from_file_location("_chk_deps", checker_path)
    chk = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(chk)
    allowed = chk.PRODUCT_PLATFORM_ALLOWED

    tmpl_dir = PACK / "templates" / "library_minimal"
    py_files = sorted(tmpl_dir.rglob("*.py"))
    assert py_files, "模板缺失"
    for py in py_files:
        text = py.read_text(encoding="utf-8")
        compile(text, str(py), "exec")  # 语法
        for line in text.splitlines():
            line = line.strip()
            if not line.startswith(("from deeparche", "import deeparche")):
                continue
            mod = line.split()[1]
            assert not mod.startswith(("deeparche.product.orch",
                                       "deeparche.product.tools",
                                       "deeparche.product.cli",
                                       "deeparche.product.agent")), \
                f"{py.name} 不得 import 产品内部: {line}"
            if mod.split(".")[1] in ("core", "llm", "orch", "builtin"):
                assert any(mod == a or mod.startswith(a + ".") for a in allowed), \
                    f"{py.name} 平台 import 不在契约清单: {mod}"

    # 2) 无 Key 装配级：main_agent 给出提示 rc=2（不真实调 LLM）
    with _InTempDir() as work:
        _registered()._tools["workspace_scaffold"].fn()
        target = work / "deeparche_workspace"
        env = {**os.environ, "PYTHONPATH": str(code_dir),
               "DEEPSEEK_API_KEY": ""}
        from deeparche.core.environment import NO_WINDOW_FLAGS
        r = subprocess.run([sys.executable, "main_agent.py", "你好"],
                           cwd=target, capture_output=True, text=True,
                           encoding="utf-8", env=env, timeout=120,
                           creationflags=NO_WINDOW_FLAGS)
        assert r.returncode == 2, (r.returncode, r.stdout, r.stderr)
        assert "DEEPSEEK_API_KEY" in (r.stdout or ""), r.stdout
    print("✅ 模板契约面/语法 + 无 Key 装配级提示（rc=2）")


def test_docs_only_and_vendor():
    """docs_only 仅 README；vendor 复制约定子集 + VENDOR_NOTES + 清单截断。"""
    with _InTempDir() as work:
        fn = _registered()._tools["workspace_scaffold"].fn
        out = fn(scaffold="docs_only")
        target = work / "deeparche_workspace"
        files = [p.name for p in target.rglob("*") if p.is_file()]
        assert files == ["README.md"], files
        assert "说明书" in (target / "README.md").read_text(encoding="utf-8")

    with _InTempDir() as work:
        fn = _registered()._tools["workspace_scaffold"].fn
        out = fn(mode="vendor")
        target = work / "deeparche_workspace"
        assert (target / "vendor" / "deeparche" / "__init__.py").is_file()
        assert (target / "vendor" / "deeparche" / "core" / "loop.py").is_file()
        assert (target / "vendor" / "deeparche" / "CONTRACT.md").is_file()
        assert (target / "VENDOR_NOTES.md").is_file()
        for excluded in ("tests", "scripts", "examples"):
            assert not (target / "vendor" / "deeparche" / excluded).exists(), \
                f"vendor 不应复制 {excluded}/"
        assert "VENDOR_NOTES.md" in out and "…（共" in out, "清单应截断可读"
        # 组合校验：library+full / vendor+minimal → 拒绝
        assert fn(scaffold="full").startswith("错误")
        assert fn(mode="library", scaffold="full").startswith("错误")
    print("✅ docs_only（仅 README）/ vendor（子集复制 + 说明 + 截断 + 组合校验）")


if __name__ == "__main__":
    tests = [
        test_generated_config_is_loadable_and_callback_arity_matches,
        test_path_uses_work_dir_not_cwd,
        test_default_generation,
        test_existing_refused_then_overwrite,
        test_name_and_path_validation,
        test_product_packs_gate_and_enabled,
        test_templates_contract_only_and_compile,
        test_docs_only_and_vendor,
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
        print(f"\nworkspace_scaffold 测试: {len(tests) - failed}/{len(tests)} "
              f"通过，{failed} 失败")
        sys.exit(1)
    print(f"\nworkspace_scaffold 测试全部通过 ✅（{len(tests)} 项）")
