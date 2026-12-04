#!/usr/bin/env python3
"""W0-1 注册契约测试（2026-10-06——注册期装配事实统一）。

覆盖（判据 1/2/3/5）：
1. **packs 通道**（`product/tools/packs/*`）：注册函数收到 `work_dir`——
   与 `register_product_tools(registry, work_dir=...)` 同值；
2. **用户 `[tools] paths` 通道**：经 `tools_loader` 加载的注册函数收到
   `work_dir`——与装配处注入同值（两通道**同构、同一契约**）；
3. **装配端到端**（`build_agent`）：注册函数实际收到的关键字名集合 =
   `{"work_dir"}`——且**不含密钥类字段**（api_key/apikey/token/secret/
   password/credential——机械断言）；
5. 契约文档与实际签名一致（`load_tool_registrars` 形参名逐字一致 +
   文档 §4 写着契约签名）。

为什么这样测：工具 fn 只能收到**模型参数**（`core/tools.py` 唯一调用入口）
⇒ 装配期事实（work_dir）只能在**注册期**捕获——所以断言点放在注册函数
实际收到的 kwargs 上，而不是 fn 的行为上。

运行：python tests/test_register_contract.py
"""

import inspect
import json
import os
import re
import sys
import tempfile
import warnings
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.product.orch.tools_loader import (  # noqa: E402
    load_tool_registrars,
    registrar_from_pack,
    stamp_user_scope,
)
from deeparche.product.tools.policy import PolicySpec  # noqa: E402

# 探针 entry：把收到的注册期事实落盘（test 侧读回——不依赖模块对象检索）
_PACK_ENTRY = '''"""W0-1 探针包（packs 通道——注册期事实）。"""
import json
import os

_RECORD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "record.json")


def register(registry, **kwargs):
    with open(_RECORD, "w", encoding="utf-8") as f:
        json.dump({"keys": sorted(kwargs), "work_dir": kwargs.get("work_dir")}, f)
    registry.add(
        name="probe_pack", description="W0-1 探针（packs 通道）",
        parameters={"type": "object", "properties": {}},
        fn=lambda: "ok", read_only=True)
'''

_USER_ENTRY = '''"""W0-1 探针工具包（用户 [tools] paths 通道——注册期事实）。"""
import json
import os

_RECORD = os.path.join(os.path.dirname(os.path.abspath(__file__)), "record.json")


def register(registry, **kwargs):
    with open(_RECORD, "w", encoding="utf-8") as f:
        json.dump({"keys": sorted(kwargs), "work_dir": kwargs.get("work_dir")}, f)
    registry.add(
        name="probe_user", description="W0-1 探针（用户通道）",
        parameters={"type": "object", "properties": {}},
        fn=lambda: "ok", read_only=True)
'''

# 密钥红线（判据 3）：注册上下文关键字名不得命中
_SECRET_RE = re.compile(r"api_key|apikey|token|secret|password|credential",
                        re.IGNORECASE)

# 对外契约文档（判据 5）
_SPEC_DOC = (code_dir.parent / "docs" / "协议规范"
             / "12_用户工具扩展规范.md")


def _write_pack(root: Path, name: str, entry_src: str,
                tools: list[str] | None = None, *, enabled=None) -> Path:
    pkg = root / name
    pkg.mkdir(parents=True)
    _tools = tools if tools is not None else [name]
    enabled_line = ""
    if enabled is not None:
        enabled_line = (f"enabled = {str(enabled).lower()}\n"
                        if isinstance(enabled, bool)
                        else f'enabled = "{enabled}"\n')
    (pkg / "tool.toml").write_text(
        '[tool]\nname = "%s"\n%s'
        'tools = %r\ncommands = []\n'
        'config_requires = []\nentry = "entry.py:register"\n'
        % (name, enabled_line, _tools),
        encoding="utf-8")
    (pkg / "entry.py").write_text(entry_src, encoding="utf-8")
    return pkg


def test_packs_channel_gets_work_dir():
    """判据 1：产品 packs 注册函数收到装配期 work_dir（与注册处同值）。"""
    from deeparche.product.tools import registry as reg_mod

    work = Path(tempfile.mkdtemp(prefix="w01_packs_")).resolve()
    packs = work / "packs"
    pkg = _write_pack(packs, "probe_pack", _PACK_ENTRY, ["probe_pack"])
    old = reg_mod.PACKS_DIR
    try:
        reg_mod.PACKS_DIR = packs
        reg = ToolRegistry()
        reg_mod.register_product_tools(reg, work_dir=str(work))
    finally:
        reg_mod.PACKS_DIR = old
    assert "probe_pack" in reg.names, (
        "packs 探针应注册（PACKS_DIR 已指向临时包）")
    rec = json.loads((pkg / "record.json").read_text(encoding="utf-8"))
    assert rec["keys"] == ["tools_config", "work_dir"], ("packs 注册期关键字集合", rec)
    assert rec["work_dir"] == str(work), ("packs 收到的 work_dir 应 = 注册处传值",
                                          rec["work_dir"], str(work))
    print("✅ 判据 1：packs 通道注册函数收到 work_dir（= register_product_tools 传值）")


def test_user_paths_channel_gets_work_dir():
    """判据 2：用户 [tools] paths 通道收到同一事实（同构、同一契约）。"""
    work = Path(tempfile.mkdtemp(prefix="w01_user_")).resolve()
    pkg = _write_pack(work / "tools", "probe_user", _USER_ENTRY,
                      ["probe_user"])
    regs = load_tool_registrars(["tools/probe_user/tool.toml"], str(work))
    assert len(regs) == 1
    reg = ToolRegistry()
    from deeparche.product.tools.namespace import make_user_registrar_group
    make_user_registrar_group(stamp_user_scope(regs))(
        reg, work_dir=str(work), tools_config={"file": {}})
    assert "probe_user" in reg.names
    assert reg._tools["probe_user"].scope == "user", \
        "归属戳记不应被包装破坏"
    rec = json.loads((pkg / "record.json").read_text(encoding="utf-8"))
    assert rec["keys"] == ["tools_config", "work_dir"], ("用户通道注册期关键字集合", rec)
    assert rec["work_dir"] == str(work), ("用户通道路收到的 work_dir", rec)
    print("✅ 判据 2：用户 [tools] paths 通道收到 work_dir（与 packs 同契约）")


def test_disabled_user_and_agent_packs_skip_quietly():
    """用户/agent 共用 load_tool_registrars：enabled=false 安静 skip、不导入。"""
    from deeparche.product.manifest import ManifestError, load_manifest

    work = Path(tempfile.mkdtemp(prefix="enabled_false_")).resolve()
    pkg = _write_pack(work / "tools", "probe_off", _USER_ENTRY,
                      ["probe_off"], enabled=False)
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        regs = load_tool_registrars(["tools/probe_off/tool.toml"], str(work))
        disabled_reg = registrar_from_pack(load_manifest(pkg / "tool.toml"))
    assert regs == [], f"disabled 包不得返回注册函数: {regs!r}"
    assert disabled_reg is None
    assert not (pkg / "record.json").exists(), "disabled 包不得导入 entry"
    assert not caught, f"enabled=false 不得 warning: {caught!r}"

    enabled = _write_pack(work / "tools", "probe_on", _USER_ENTRY,
                          ["probe_on"], enabled=True)
    regs = load_tool_registrars(["tools/probe_on/tool.toml"], str(work))
    assert len(regs) == 1, "enabled=true 必须正常返回注册函数"
    assert enabled.is_dir()

    bad = _write_pack(work / "tools", "probe_bad", _USER_ENTRY,
                      ["probe_bad"], enabled="false")
    try:
        load_manifest(bad / "tool.toml")
    except ManifestError:
        pass
    else:
        raise AssertionError("enabled 非 bool 必须失败可见")
    print("✅ enabled=false 用户/agent 包安静 skip；非 bool 可见失败")


def test_disabled_product_pack_skips():
    """内置 packs 通道：enabled=false 不注册、不 notice/warning。"""
    from deeparche.product.tools import registry as reg_mod

    work = Path(tempfile.mkdtemp(prefix="enabled_false_pack_")).resolve()
    packs = work / "packs"
    _write_pack(packs, "probe_pack", _PACK_ENTRY, ["probe_pack"],
                enabled=False)
    old = reg_mod.PACKS_DIR
    try:
        reg_mod.PACKS_DIR = packs
        reg = ToolRegistry()
        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            reg_mod.register_product_tools(reg, work_dir=str(work))
    finally:
        reg_mod.PACKS_DIR = old
    assert "probe_pack" not in reg.names, reg.names
    assert not caught, f"内置 disabled pack 不得 warning: {caught!r}"
    print("✅ 内置 pack enabled=false 安静 skip（不注册/不 warning）")


def _assembly_kwargs() -> dict:
    """装配端到端（build_agent）——注册函数实际收到的关键字。"""
    from deeparche.orch.bootstrap import build_agent

    seen: dict = {}

    def registrar(registry, **kwargs):
        seen.update(kwargs)
        registry.add(name="probe_asm", description="W0-1 探针（装配）",
                     parameters={"type": "object", "properties": {}},
                     fn=lambda: "ok", read_only=True)

    work = tempfile.mkdtemp(prefix="w01_asm_")
    comps = build_agent(api_key="k", base_url="https://x", model="m",
                        work_dir=work,
                        register_tools=lambda registry: None,
                        tool_registrars=[registrar])
    assert "probe_asm" in comps.tools.names, "装配注册应可用"
    assert seen == {"work_dir": work, "tools_config": None}, (
        "装配注入的关键字集合", seen, work)
    return seen


def test_assembly_injects_same_contract():
    """判据 2（装配端到端）：BuildConfig.work_dir ⇒ 注册函数 kwargs。"""
    seen = _assembly_kwargs()
    assert seen["work_dir"].startswith(tempfile.gettempdir()), seen
    print("✅ 判据 2（端到端）：build_agent 注入 work_dir = BuildConfig.work_dir")


def test_registration_context_has_no_secret_fields():
    """判据 3：注册上下文关键字名不含密钥类字段（机械断言）。"""
    seen = _assembly_kwargs()
    bad = sorted(k for k in seen if _SECRET_RE.search(k))
    assert not bad, ("注册上下文不得含密钥类字段", bad)
    assert sorted(seen) == ["tools_config", "work_dir"], (
        "注册上下文键集合", sorted(seen))
    print("✅ 判据 3：注册上下文键集合 = ['tools_config', 'work_dir']（无密钥类字段）")


def test_doc_matches_signature():
    """判据 5：契约文档与实际签名逐字一致（形参名 + 契约写法）。"""
    params = list(inspect.signature(load_tool_registrars).parameters)
    assert params == [
        "specs", "work_dir", "extra_dirs", "policy",
        "source_prefix"], params
    doc = _SPEC_DOC.read_text(encoding="utf-8")
    assert ("load_tool_registrars(specs, work_dir, extra_dirs=None, *,"
            "\n                     policy=None,"
            '\n                     source_prefix="user_tools") -> list[Callable]'
            ) in doc, "协议规范 12 第 3 节签名应与实现一致"
    assert "def register(registry, *, work_dir, tools_config=None) -> None:" in doc, \
        "协议规范 12 第 4 节应写明统一契约签名"
    ext = (code_dir / "deeparche" / "docs" / "extending.md").read_text(
        encoding="utf-8")
    assert "def register(registry, *, work_dir, tools_config=None):" in ext, \
        "扩展点指南 §1 应写明统一契约签名"
    print("✅ 判据 5：文档签名与实现一致（12 §3/§4 + extending §1）")


def test_builtin_registry_takes_full_tools_config():
    """判据 4：builtin registry 收完整 [tools]，file_tools 才收 file_config。"""
    import unittest.mock as mock

    from deeparche.builtin.registry import register_generic_tools

    params = list(inspect.signature(register_generic_tools).parameters)
    assert "tools_config" in params, params
    assert "file_config" not in params, params
    assert "websearch_provider" in params, params

    captured: dict = {}
    provider = object()

    def fake_file(registry, work_dir, *, file_config=None, **kwargs):
        captured["file_config"] = file_config

    def fake_websearch(registry, provider_arg, **kwargs):
        captured["provider"] = provider_arg

    work = tempfile.mkdtemp(prefix="w01_builtin_")
    with mock.patch("deeparche.builtin.file_tools.register_file_tools", fake_file), \
            mock.patch("deeparche.builtin.websearch_tool.register_web_search_tool",
                       fake_websearch):
        register_generic_tools(
            ToolRegistry(), work,
            tools_config={"file": {"skip_dirs": ["probe"]}},
            websearch_provider=provider)
    assert captured["file_config"] == {"skip_dirs": ["probe"]}, captured
    assert captured["provider"] is provider, captured
    print("✅ 判据 4：builtin registry 收完整 tools_config；file_tools 保留 file_config")


def test_internal_tool_conflict_guard_negative():
    """内部冲突守卫必须对 synthetic internal/internal 重名报错。"""
    from deeparche.product.tools.namespace import (
        PRIORITY_INTERNAL, RegistrationUnit)
    from deeparche.scripts.tool_conflicts import find_conflicts

    def _unit(source):
        return RegistrationUnit(
            namespace="probe", owner_key="probe", source=source,
            priority=PRIORITY_INTERNAL, tools=["x"], commands=[],
            config_requires=[])
    errors = find_conflicts([_unit("a"), _unit("b")])
    assert any("internal/internal" in e and "x" in e
               for e in errors), errors
    print("✅ 内部工具冲突守卫负向测试（synthetic internal/internal 重名）")


def test_internal_prefix_guard_negative():
    """内部工具包不得使用 prefix=true（P2-2——find_conflicts 显式拒绝）。"""
    from deeparche.product.tools.namespace import (
        PRIORITY_INTERNAL, RegistrationUnit)
    from deeparche.scripts.tool_conflicts import find_conflicts

    unit = RegistrationUnit(
        namespace="probe", owner_key="probe", source="synthetic/internal",
        priority=PRIORITY_INTERNAL, tools=["x"], commands=[],
        config_requires=[], prefix=True)
    errors = find_conflicts([unit])
    assert any("不得使用 prefix=true" in e for e in errors), errors
    assert any("final name 不得含 __" in e for e in errors), errors
    print("✅ 内部工具 prefix=true 守卫负向测试（显式拒绝）")


def test_internal_guard_covers_agent_tools():
    """P2-3：内部守卫枚举同时覆盖 agent 级 tool pack（plan_writer）。"""
    from deeparche.scripts.tool_conflicts import collect_units

    units = collect_units()
    unit = next((u for u in units if u.namespace == "plan_writer"), None)
    assert unit is not None, [u.namespace for u in units]
    assert unit.prefix is False
    assert set(unit.public_names) == {"plan_write", "plan_read", "plan_list"}
    assert unit.source == "agent_tools/plan/plan_writer", unit.source
    print("✅ 内部守卫覆盖 agent 级工具（plan_writer flat）")


def test_namespace_rules_and_collision_matrix():
    """D：namespace/local 规则 + internal/user 冲突矩阵。"""
    from deeparche.product.tools.namespace import (
        NamespaceRegistry, PRIORITY_INTERNAL, PRIORITY_USER, RegistrationPlan,
        RegistrationUnit, public_name, split_public_name, validate_segment)

    for bad in ("_x", "x_", "a__b", "a___b", "a____b", "a__b__c",
                "a.b", "a/b", "a b", "a--b", "-a"):
        try:
            validate_segment(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法 segment 应拒绝: {bad!r}")
    assert public_name("goal", "set") == "goal__set"
    assert public_name("code_index", "index") == "code_index__index"
    assert public_name("a-b", "c-d") == "a-b__c-d"
    assert split_public_name("a__b") == ("a", "b")
    for bad in ("a___b", "a____b", "a__b__c", "a__", "__b"):
        try:
            split_public_name(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法 public_name 应拒绝: {bad!r}")

    reg = ToolRegistry()
    proxy = NamespaceRegistry(reg, "ns", prefix=True)

    @proxy.register(name="x", description="x",
                    parameters={"type": "object", "properties": {}},
                    read_only=True)
    def _x():
        return "x"

    proxy.add("y", description="y",
              parameters={"type": "object", "properties": {}},
              fn=lambda: "y", read_only=True)
    assert "ns__x" in reg.names and "ns__y" in reg.names, sorted(reg.names)
    flat_reg = ToolRegistry()
    flat_proxy = NamespaceRegistry(flat_reg, "ns")
    flat_proxy.add("flat_tool", description="flat",
                   parameters={"type": "object", "properties": {}},
                   fn=lambda: "flat", read_only=True)
    assert "flat_tool" in flat_reg.names and "ns__flat_tool" not in flat_reg.names

    def _u(ns, priority, tools=("x",), commands=()):
        return RegistrationUnit(
            namespace=ns, owner_key=ns, source=ns, priority=priority,
            tools=list(tools), commands=list(commands), config_requires=[])

    try:
        _u("empty", PRIORITY_INTERNAL, tools=()).validate()
    except ValueError:
        pass
    else:
        raise AssertionError("tools=[] 必须拒绝")
    flat_unit = _u("ns", PRIORITY_INTERNAL, tools=("flat_name",))
    assert flat_unit.prefix is False and flat_unit.public_names == ["flat_name"]
    pref_unit = _u("ns", PRIORITY_INTERNAL, tools=("local_name",))
    pref_unit.prefix = True
    assert pref_unit.public_names == ["ns__local_name"]
    bad_flat = _u("ns", PRIORITY_INTERNAL, tools=("a__b",))
    try:
        bad_flat.validate()
    except ValueError:
        pass
    else:
        raise AssertionError("prefix=false 名称含 __ 必须拒绝")

    internal_a = _u("same", PRIORITY_INTERNAL)
    internal_b = _u("same", PRIORITY_INTERNAL)
    plan = RegistrationPlan()
    plan.plan([internal_a, internal_b])
    assert not plan.approved and len(plan.rejected) == 2, plan.approved

    internal = _u("same", PRIORITY_INTERNAL)
    user = _u("same", PRIORITY_USER)
    plan = RegistrationPlan()
    plan.plan([internal, user])
    assert plan.approved == [internal] and plan.rejected == [user]

    user1 = _u("same", PRIORITY_USER)
    user2 = _u("same", PRIORITY_USER)
    plan = RegistrationPlan()
    plan.plan([user1, user2])
    assert not plan.approved and len(plan.rejected) == 2
    print("✅ D：namespace 规则 + internal/user 冲突矩阵")


def _policy_unit(namespace: str, priority: int, source: str,
                 package_ref: str = ""):
    from deeparche.product.tools.namespace import RegistrationUnit
    return RegistrationUnit(
        namespace=namespace, owner_key=namespace, source=source,
        priority=priority, tools=["x"], commands=[],
        config_requires=[], package_ref=package_ref)


def test_package_ref_parser_and_policy_config():
    """PackageRef：canonical grammar / [tools.policy] / 旧键 fail-visible。"""
    from deeparche.product.tools.namespace import (
        PackageRef,
        package_ref_from_source,
        parse_package_ref,
        serialize_package_ref,
    )

    cases = {
        "builtin:process": ("builtin", ("process",)),
        "product:goal": ("product", ("goal",)),
        "user:my-tool": ("user", ("my-tool",)),
        "agent:reviewer/plan": ("agent", ("reviewer", "plan")),
        "channel:webui/echo": ("channel", ("webui", "echo")),
    }
    for text, (kind, parts) in cases.items():
        ref = parse_package_ref(text)
        assert (ref.kind, ref.parts) == (kind, parts), (text, ref)
        assert serialize_package_ref(ref) == text
        assert PackageRef.parse(text) == ref
    for bad in ("", "builtin", "Builtin:x", "builtin:", "builtin:pro*",
                "builtin:a/b/c", "builtin:file/extra", "agent:reviewer",
                "user:a b", "user:a:b"):
        try:
            parse_package_ref(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法 PackageRef 必须失败: {bad!r}")

    assert str(package_ref_from_source("builtin/file", "file")) == "builtin:file"
    assert str(package_ref_from_source("product_packs/goal", "goal")) == "product:goal"
    assert str(package_ref_from_source("user_tools/my-tool", "my-tool")) == "user:my-tool"
    assert str(package_ref_from_source(
        "agent_tools/reviewer/plan", "plan")) == "agent:reviewer/plan"
    try:
        package_ref_from_source("agent_tools/foo", "foo")
    except ValueError:
        pass
    else:
        raise AssertionError("A4：单段 agent source 不得猜 agent:unknown")
    assert str(package_ref_from_source(
        "channel:webui/echo", "echo")) == "channel:webui/echo"
    policy = PolicySpec.from_tools_config(
        {"policy": {"exclude_packages": ["builtin:process"]}})
    assert not policy.admit_package("builtin:process")
    assert policy.admit_package("user:process")
    assert PolicySpec.from_tools_config({}).admit_package("builtin:process")
    # 根 [tools] owned 顶层：动态 [tools.<tool>] 子表交给 handler；未知标量键
    # 必须按 unknown-key scoped schema 失败（旧键自然落入该分支）。
    assert PolicySpec.from_tools_config(
        {"file": {"skip_dirs": []}, "policy": {}}).admit_package(
            "builtin:process")
    try:
        PolicySpec.from_tools_config({"bogus": 1})
        assert False, "根 [tools] 未知标量键应失败"
    except ValueError as exc:
        assert "未知键" in str(exc) and "bogus" in str(exc), exc
    for bad in ({"disabled_packages": ["builtin:process"]},
                {"allow": ["file_read"]},
                {"deny": ["file_write"]},
                {"policy": {"disabled_packages": ["builtin:process"]}},
                {"policy": {"exclude_packages": "builtin:process"}},
                {"policy": {"exclude_packages": ["builtin:"]}},
                {"policy": {"exclude_packages": [1]}},
                {"policy": {"only_tools": ["bad name"]}}):
        try:
            PolicySpec.from_tools_config(bad)
        except ValueError:
            pass
        else:
            raise AssertionError(f"非法 [tools.policy] 必须失败: {bad!r}")
    print("✅ PackageRef parser/serializer + [tools.policy] 语法边界（旧键 fail-visible）")


def test_package_admission_matrix_and_missing_ref():
    """PackageAdmissionPlan：disabled no-op / namespace 矩阵 / catalog 状态。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.tools.namespace import (
        PRIORITY_INTERNAL,
        PRIORITY_USER,
        PackageAdmissionPlan,
        PackageCatalog,
        PackageRef,
    )

    reg = ToolRegistry()
    catalog = PackageCatalog()
    plan = PackageAdmissionPlan(
        reg,
        policy=PolicySpec(exclude_packages=(
            PackageRef.parse("builtin:process"),)),
        catalog=catalog)
    internal = _policy_unit("process", PRIORITY_INTERNAL,
                            "builtin/process", "builtin:process")
    external = _policy_unit("process", PRIORITY_USER,
                            "user_tools/process", "user:process")
    plan.plan([internal, external])
    assert plan.approved == [external], plan.approved
    assert internal in plan.rejected
    assert catalog.get("builtin:process").status == "disabled"

    # 已启用的 internal namespace 不能被外部同名包共享。
    reg2 = ToolRegistry()
    cat2 = PackageCatalog()
    internal2 = _policy_unit("same", PRIORITY_INTERNAL,
                             "builtin/same", "builtin:same")
    cat2.record(internal2, "enabled")
    external2 = _policy_unit("same", PRIORITY_USER,
                             "user_tools/same", "user:same")
    plan2 = PackageAdmissionPlan(reg2, catalog=cat2)
    plan2.plan([external2])
    assert plan2.rejected == [external2], plan2.approved

    # internal/internal 与 user/user 冲突均拒绝；missing ref 正常 no-op。
    plan3 = PackageAdmissionPlan(
        ToolRegistry(),
        policy=PolicySpec(exclude_packages=(
            PackageRef.parse("user:missing"),)),
        catalog=PackageCatalog())
    a = _policy_unit("dup", PRIORITY_INTERNAL, "builtin/dup", "builtin:dup")
    b = _policy_unit("dup", PRIORITY_INTERNAL, "product_packs/dup", "product:dup")
    c = _policy_unit("u", PRIORITY_USER, "user_tools/a", "user:a")
    d = _policy_unit("u", PRIORITY_USER, "user_tools/b", "user:b")
    plan3.plan([a, b, c, d])
    assert not plan3.approved, plan3.approved
    assert len(plan3.rejected) == 4, plan3.rejected
    print("✅ PackageAdmissionPlan：policy no-op + namespace 矩阵 + catalog")


def test_policy_denied_user_agent_pack_not_imported():
    """policy 拒绝 user/agent package：manifest 后、entry import 前短路。"""
    from deeparche.product.orch.tools_loader import load_tool_registrars
    from deeparche.product.tools.namespace import PackageRef

    work = Path(tempfile.mkdtemp(prefix="pkg_no_import_")).resolve()

    def _entry(marker: Path, tool: str) -> str:
        return (
            "from pathlib import Path\n"
            f"Path({str(marker)!r}).write_text('imported', encoding='utf-8')\n"
            "def register(registry, *, work_dir, tools_config=None):\n"
            f"    registry.add(name={tool!r}, description='x', "
            "parameters={'type':'object','properties':{}}, "
            "fn=lambda: 'x', read_only=True)\n"
        )

    user_marker = work / "user.marker"
    _write_pack(work / "user", "my-tool",
                _entry(user_marker, "my_tool"), ["my_tool"])
    regs = load_tool_registrars(
        ["user/my-tool/tool.toml"], str(work),
        policy=PolicySpec(exclude_packages=(PackageRef.parse("user:my-tool"),)),
        source_prefix="user_tools")
    assert len(regs) == 1, "policy 拒绝也需要 manifest 占位以进入 catalog"
    assert not user_marker.exists(), "policy 拒绝的 user entry 被 import"
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.tools.namespace import (
        make_user_registrar_group, package_catalog_snapshot,
    )
    reg = ToolRegistry()
    make_user_registrar_group(regs)(
        reg, work_dir=str(work),
        tools_config={"policy": {"exclude_packages": ["user:my-tool"]}})
    entries = {e["package_ref"]: e for e in package_catalog_snapshot(reg)}
    assert entries["user:my-tool"]["status"] == "disabled", entries
    assert entries["user:my-tool"]["category"] == "user", entries
    regs = load_tool_registrars(
        ["user/my-tool/tool.toml"], str(work), source_prefix="user_tools")
    assert len(regs) == 1, regs
    assert user_marker.exists(), "enabled user entry 未 import"

    agent_marker = work / "agent.marker"
    _write_pack(work / "agent", "my-agent-pack",
                _entry(agent_marker, "agent_tool"), ["agent_tool"])
    regs = load_tool_registrars(
        ["agent/my-agent-pack/tool.toml"], str(work),
        policy=PolicySpec(exclude_packages=(
            PackageRef.parse("agent:reviewer/my-agent-pack"),)),
        source_prefix="agent_tools/reviewer")
    assert len(regs) == 1, "policy 拒绝也需要 manifest 占位"
    assert not agent_marker.exists(), "policy 拒绝的 agent entry 被 import"
    regs = load_tool_registrars(
        ["agent/my-agent-pack/tool.toml"], str(work),
        source_prefix="agent_tools/reviewer")
    assert len(regs) == 1, regs
    assert agent_marker.exists(), "enabled agent entry 未 import"
    print("✅ policy 拒绝 user/agent：entry import 前短路；enabled 契约保持")


def test_model_info_disabled_in_subagent_callback():
    """builtin:model_info disabled 时，subagent 回调不得注册 model_info。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.orch.app import register_subagent_tool

    class _Manager:
        inject_messages = {}
        allow_model_change = False

    def _cfg(*refs: str) -> dict:
        return {"tools": {"policy": {"exclude_packages": list(refs)}}}

    from deeparche.product.tools.namespace import (
        package_catalog_snapshot,
        record_runtime_package_catalog,
    )

    reg = ToolRegistry()
    cfg = _cfg("builtin:model_info")
    register_subagent_tool(reg, _Manager(), {}, cfg, {})
    assert "subagent" in reg.names, reg.names
    assert "model_info" not in reg.names, reg.names
    record_runtime_package_catalog(reg, cfg["tools"])
    entries = {e["package_ref"]: e for e in package_catalog_snapshot(reg)}
    assert entries["builtin:subagent"]["status"] == "enabled", entries
    assert entries["builtin:model_info"]["status"] == "disabled", entries

    reg2 = ToolRegistry()
    cfg2 = _cfg("builtin:subagent")
    register_subagent_tool(reg2, _Manager(), {}, cfg2, {})
    assert "subagent" not in reg2.names, reg2.names
    assert "model_info" in reg2.names, reg2.names
    record_runtime_package_catalog(reg2, cfg2["tools"])
    entries2 = {e["package_ref"]: e for e in package_catalog_snapshot(reg2)}
    assert entries2["builtin:subagent"]["status"] == "disabled", entries2
    assert entries2["builtin:model_info"]["status"] == "enabled", entries2
    print("✅ model_info / subagent 回调按 PackageRef 独立过滤 + catalog")


def test_callback_filter_unknown_name_fails_visible():
    """禁用包回调注册未知名称必须 fail-visible，不能静默绕过。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.tools.namespace import PackageFilterRegistry

    reg = ToolRegistry()
    proxy = PackageFilterRegistry(
        reg, blocked_tools={"blocked"},
        strict=True, allowed_tools={"known"}, allowed_commands={"/known"})
    assert proxy.add(
        name="blocked", description="x",
        parameters={"type": "object", "properties": {}},
        fn=lambda: "x") is None
    try:
        proxy.add(name="unknown", description="x",
                  parameters={"type": "object", "properties": {}},
                  fn=lambda: "x")
    except ValueError as exc:
        assert "无法归属" in str(exc), exc
    else:
        raise AssertionError("未知回调名称必须失败")
    from deeparche.core.tools import CommandDef
    proxy2 = PackageFilterRegistry(
        reg, blocked_commands={"/blocked-alias"},
        allowed_commands={"/known"})
    proxy2.add_command(CommandDef(
        "/known", "known", lambda ctx, arg: None,
        aliases=("/blocked-alias",)))
    assert reg.find_command("/known") is None, \
        "blocked alias 未阻止整条命令注册"
    print("✅ 禁包回调未知工具名 fail-visible + alias 不可绕过")


def test_disabled_internal_external_same_namespace_real_flow():
    """真实注册：禁用 builtin 包后同名 user 包可加载；catalog 保留 disabled。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.orch.tools_loader import load_tool_registrars
    from deeparche.product.tools.namespace import (
        make_user_registrar_group,
        package_catalog_snapshot,
    )
    from deeparche.product.tools.registry import register_product_tools

    work = Path(tempfile.mkdtemp(prefix="pkg_policy_")).resolve()
    pkg = _write_pack(work / "tools", "process", _USER_ENTRY, ["probe_user"])
    cfg = {"product_packs": False,
           "policy": {"exclude_packages": ["builtin:process"]}}
    reg = ToolRegistry()
    register_product_tools(reg, work_dir=str(work), tools_config=cfg)
    assert "process_start" not in reg.names
    regs = load_tool_registrars(["tools/process/tool.toml"], str(work))
    make_user_registrar_group(regs)(
        reg, work_dir=str(work), tools_config=cfg)
    assert "probe_user" in reg.names, reg.names
    entries = {e["package_ref"]: e for e in package_catalog_snapshot(reg)}
    assert entries["builtin:process"]["status"] == "disabled"
    assert entries["user:process"]["status"] == "enabled"
    print("✅ 真实流程：disabled internal + external same namespace -> external 加载")


def test_disabled_product_package_real_flow():
    """真实产品 pack：product:<pack> 禁用后整包不 build，catalog 可见。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.tools.namespace import package_catalog_snapshot
    from deeparche.product.tools.registry import register_product_tools

    work = Path(tempfile.mkdtemp(prefix="pkg_product_")).resolve()
    reg = ToolRegistry()
    register_product_tools(
        reg, work_dir=str(work),
        tools_config={"policy": {"exclude_packages": ["product:goal"]}},
        persistent_context_getter=None)
    assert "goal_set" not in reg.names, reg.names
    entries = {e["package_ref"]: e for e in package_catalog_snapshot(reg)}
    assert entries["product:goal"]["status"] == "disabled", entries
    assert entries["product:code_index"]["status"] == "enabled", entries
    for ref in ("builtin:subagent", "builtin:skills", "builtin:mcp",
                "builtin:model_info"):
        assert ref in entries, (ref, entries)
        assert entries[ref]["status"] in ("not_active", "enabled"), entries[ref]
    print("✅ product:<pack> disabled：不 build，catalog 状态可验证")


def test_channel_package_scope_disabled_and_catalog_isolated():
    """channel scope：独立 catalog，disabled channel ref 不注册且 no-op。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.tools.namespace import (
        PackageCatalog,
        PackageRef,
        package_catalog_snapshot,
    )
    from deeparche.product.tools.registry import register_tool_pack_root

    work = Path(tempfile.mkdtemp(prefix="pkg_channel_")).resolve()
    _write_pack(work / "packs", "probe", _PACK_ENTRY, ["probe_pack"])
    reg = ToolRegistry()
    channel_catalog = PackageCatalog()
    names = register_tool_pack_root(
        reg, work / "packs", source_prefix="channel:demo",
        work_dir=str(work), catalog=channel_catalog,
        policy=PolicySpec(exclude_packages=(
            PackageRef.parse("channel:demo/probe"),)))
    assert names == [], names
    assert "probe_pack" not in reg.names
    assert channel_catalog.get("channel:demo/probe").status == "disabled"
    assert package_catalog_snapshot(reg) == [], "渠道 catalog 不得混入全局"
    # 渠道激活/重新启用时复用同一 admission，scope catalog 独立更新。
    names2 = register_tool_pack_root(
        reg, work / "packs", source_prefix="channel:demo",
        work_dir=str(work), catalog=channel_catalog)
    assert names2 == ["probe_pack"], names2
    assert "probe_pack" in reg.names
    assert channel_catalog.get("channel:demo/probe").status == "enabled"
    assert package_catalog_snapshot(reg) == [], "渠道 unit 不得进全局 catalog"
    print("✅ channel scope：独立 admission/catalog + active/inactive")


def _reg_unit(name: str, ref: str, fn, *, tools=None, commands=None,
              namespace: str = "pkg", prefix: bool = True):
    from deeparche.product.tools.namespace import (
        PRIORITY_USER, RegistrationUnit,
    )
    return RegistrationUnit(
        namespace=namespace, owner_key=namespace,
        source=f"user_tools/{name}", package_ref=ref,
        priority=PRIORITY_USER,
        tools=list(tools or ["probe"]), commands=list(commands or []),
        config_requires=[], prefix=prefix, registrar=fn)


def test_admission_strict_failure_not_lock_catalog_and_retry():
    """B2：registrar 异常传播；旧 catalog 保持 enabled；同包可重试成功。"""
    from deeparche.product.tools.namespace import (
        PackageAdmissionPlan, PackageCatalog, package_catalog,
    )

    reg = ToolRegistry()
    catalog = PackageCatalog()
    ref = "user:probe"

    def _ok(target, **kwargs):
        target.add(name="probe", description="ok",
                   parameters={"type": "object", "properties": {}},
                   fn=lambda: "ok", read_only=True)

    def _boom(target, **kwargs):
        raise RuntimeError("registrar boom")

    first = _reg_unit("probe", ref, _ok)
    plan = PackageAdmissionPlan(reg, catalog=catalog)
    plan.plan([first])
    plan.register(reg, work_dir="W")
    old = reg.get("pkg__probe")
    assert old is not None and catalog.get(ref).status == "enabled"

    bad = PackageAdmissionPlan(reg, catalog=catalog)
    bad.plan([_reg_unit("probe", ref, _boom)])
    try:
        bad.register(reg, work_dir="W", strict=True)
    except RuntimeError as exc:
        assert "registrar boom" in str(exc), exc
    else:
        raise AssertionError("strict registrar 失败必须上抛")
    assert reg.get("pkg__probe") is old, "失败必须恢复旧工具"
    assert catalog.get(ref).status == "enabled", \
        "替换失败不得把 catalog 写成 rejected 锁死重试"

    retry = PackageAdmissionPlan(reg, catalog=catalog)
    retry.plan([_reg_unit("probe", ref, _ok)])
    retry.register(reg, work_dir="W")
    assert reg.get("pkg__probe") is not None
    assert catalog.get(ref).status == "enabled"
    print("✅ B2：strict 失败传播 + 旧 catalog 不锁死 + 同包重试成功")


def test_strict_product_registration_propagates_registrar_failure():
    """B2：真实产品注册面 strict=True 不被 admission 吞掉。"""
    from unittest import mock
    from deeparche.product.tools import registry as reg_mod

    work = Path(tempfile.mkdtemp(prefix="strict_prod_")).resolve()
    real = reg_mod._builtin_package_registrar

    def _fake(name, context):
        if name == "file":
            def _boom(*a, **k):
                raise RuntimeError("file registrar boom")
            return _boom
        return real(name, context)

    reg = ToolRegistry()
    with mock.patch.object(reg_mod, "_builtin_package_registrar", _fake):
        try:
            reg_mod.register_product_tools(
                reg, work_dir=str(work), persistent_context_getter=None,
                strict=True)
        except RuntimeError as exc:
            assert "file registrar boom" in str(exc), exc
        else:
            raise AssertionError("strict 产品注册失败未传播")
    # 去掉失败注入后同一 registry 可重试（catalog 未留 rejected 锁）。
    reg_mod.register_product_tools(
        reg, work_dir=str(work), persistent_context_getter=None)
    assert "file_read" in reg.names, "重试后产品工具必须正常注册"
    print("✅ B2：产品注册 strict 传播 + 失败后可重试")


def test_invalid_package_ref_skips_pack_with_notice():
    """B3：非法 PackageRef 只跳过该包 + 可见 warning，不整体崩溃。"""
    work = Path(tempfile.mkdtemp(prefix="bad_ref_")).resolve()
    _write_pack(work / "user", "bad.name", _USER_ENTRY, ["probe_user"])
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        regs = load_tool_registrars(
            ["user/bad.name/tool.toml"], str(work),
            source_prefix="user_tools")
    assert regs == [], regs
    assert any("非法包引用" in str(w.message) for w in caught), \
        [str(w.message) for w in caught]
    print("✅ B3：非法 PackageRef 跳过单包 + 可见 warning")


def test_package_replace_clears_old_commands_and_aliases():
    """B7：同包 replace 必须原子替换 tools + commands + aliases。"""
    from deeparche.core.tools import CommandDef
    from deeparche.product.tools.namespace import PackageAdmissionPlan

    reg = ToolRegistry()
    ref = "user:probe"

    def _first(target, **kwargs):
        target.add(name="probe", description="old",
                   parameters={"type": "object", "properties": {}},
                   fn=lambda: "old", read_only=True)
        target.add_command(CommandDef(
            "/old", "old command", lambda ctx, arg: None,
            aliases=("/legacy",)))

    def _second(target, **kwargs):
        target.add(name="probe", description="new",
                   parameters={"type": "object", "properties": {}},
                   fn=lambda: "new", read_only=True)
        target.add_command(CommandDef(
            "/new", "new command", lambda ctx, arg: None))

    first = _reg_unit("probe", ref, _first, commands=["/old"])
    plan = PackageAdmissionPlan(reg)
    plan.plan([first])
    plan.register(reg, work_dir="W")
    assert reg.find_command("/old") is not None
    assert reg.find_command("/legacy") is not None

    second = _reg_unit("probe", ref, _second, commands=["/new"])
    plan2 = PackageAdmissionPlan(reg)
    plan2.plan([second])
    plan2.register(reg, work_dir="W")
    assert reg.find_command("/old") is None, "旧命令仍可执行"
    assert reg.find_command("/legacy") is None, "旧 alias 仍可执行"
    assert reg.find_command("/new") is not None
    print("✅ B7：replace 后旧 commands/aliases 不可执行")


def test_agent_unload_removes_catalog_entries():
    """B8：agent 切出后 catalog 不再残留 enabled，同 namespace 可被下一 agent 使用。"""
    from types import SimpleNamespace
    from deeparche.product.orch.agents import (
        _unload_agent_capabilities, get_agent_state,
    )
    from deeparche.product.tools.namespace import (
        PackageAdmissionPlan, PackageCatalog, package_catalog,
    )

    reg = ToolRegistry()
    reg.add(name="shared__probe", description="agent A",
            parameters={"type": "object", "properties": {}},
            fn=lambda: "a", read_only=True, scope="agent:A")

    from deeparche.product.tools.namespace import (
        PRIORITY_USER, RegistrationUnit,
    )
    unit_a = RegistrationUnit(
        namespace="shared", owner_key="shared",
        source="agent_tools/A/probe", package_ref="agent:A/probe",
        priority=PRIORITY_USER, tools=["shared__probe"], commands=[],
        config_requires=[], prefix=False)
    package_catalog(reg).record(unit_a, "enabled")
    comps = SimpleNamespace(loop=SimpleNamespace(tools=reg))
    state = get_agent_state(comps)
    state.tool_added.add("shared__probe")
    _unload_agent_capabilities(comps, "A", master_tools=reg)
    assert package_catalog(reg).get("agent:A/probe") is None, \
        "agent 切出后 catalog 仍保留 enabled"

    def _b(target, **kwargs):
        target.add(name="probe", description="agent B",
                   parameters={"type": "object", "properties": {}},
                   fn=lambda: "b", read_only=True)

    unit_b = _reg_unit("B/probe", "agent:B/probe", _b,
                       tools=["probe"], namespace="shared", prefix=True)
    plan = PackageAdmissionPlan(reg)
    plan.plan([unit_b])
    assert unit_b in plan.approved, plan.rejected
    plan.register(reg, work_dir="W")
    assert "shared__probe" in reg.names
    print("✅ B8：agent 切出清 catalog；同 namespace 下一 agent 可加载")

def test_builtin_register_rejects_unknown_kwargs():
    """A5：内置包入口不再 `**_**` 吞未知关键字。"""
    from deeparche.builtin.registry import register_builtin_package
    reg = ToolRegistry()
    try:
        register_builtin_package("file", reg, "W", unexpected_kw=1)
    except TypeError as exc:
        assert "unexpected_kw" in str(exc), exc
    else:
        raise AssertionError("未知内置包关键字必须 fail-visible")
    print("✅ A5：register_builtin_package 未知关键字 fail-visible")

def test_package_catalog_user_surfaces_and_completion():
    """B12：/tools /config list packages config_info 同源 catalog + PackageRef 补全。"""
    import tempfile
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.api.commands import register_commands
    from deeparche.product.orch.actions.base import CommandContext
    from deeparche.product.orch.command_args import resolve_args
    from deeparche.product.tools.namespace import (
        PRIORITY_INTERNAL, RegistrationUnit, package_catalog,
    )
    from deeparche.product.tools.packs.config_info.config_info_tool import (
        register_config_info_tool,
    )
    from deeparche.builtin.registry import register_global_commands

    reg = ToolRegistry()
    reg.add(name="probe_tool", description="probe",
            parameters={"type": "object", "properties": {}},
            fn=lambda: "ok", read_only=True)
    register_global_commands(reg)
    register_commands(reg)

    def _unit(ref, source, ns, status, req=()):
        u = RegistrationUnit(
            namespace=ns, owner_key=ns, source=source, package_ref=ref,
            priority=PRIORITY_INTERNAL, tools=["probe_tool"], commands=[],
            config_requires=list(req), registrar=None)
        package_catalog(reg).record(u, status,
                                   "[tools.policy] 拒绝" if status == "disabled" else "")
        return u

    _unit("builtin:file", "builtin/file", "file", "enabled", ["approval"])
    _unit("user:foo", "user_tools/foo", "foo", "disabled", ["key"])
    _unit("agent:reviewer/bar", "agent_tools/reviewer/bar", "bar", "enabled", [])

    out: list[str] = []
    ctx = CommandContext(master_tools=reg, tools=reg,
                         work_dir=tempfile.mkdtemp(prefix="catalog_ui_"))
    ctx.emit = lambda text, level="info": out.append(text)
    reg.find_command("/tools").handler(ctx, "")
    text = "\n".join(out)
    assert "builtin:file" in text and "user:foo" in text, text
    assert "config_requires=approval" in text and "[disabled]" in text, text

    out.clear()
    assert reg.find_command("/config").handler(ctx, "list packages").ok
    text = "\n".join(out)
    assert "builtin:file" in text and "user:foo" in text, text

    register_config_info_tool(reg, work_dir=ctx.work_dir)
    info = reg.get("config_info").fn(topic="packages")
    assert "builtin:file" in info and "user:foo" in info, info
    assert "config_requires=approval" in info, info
    tools_info = reg.get("config_info").fn(topic="tools")
    assert "包目录" in tools_info and "builtin:file" in tools_info, tools_info

    refs = [e["package_ref"] for e in package_catalog(reg).snapshot()]
    rows = resolve_args("package_refs", package_refs=refs)
    assert {r[0] for r in rows} >= {"builtin:file", "user:foo"}, rows
    print("✅ B12：catalog 用户面（/tools /config / config_info）+ PackageRef 补全")

def test_product_registration_rebuild_no_duplicate_warning():
    """`/sandbox` 重建复用同一 registry：同包替换不得产生重复注册告警。"""
    import contextlib
    import io

    from deeparche.product.tools.registry import register_product_tools

    work = tempfile.mkdtemp(prefix="prod_rebuild_")
    reg = ToolRegistry()
    register_product_tools(
        reg, work_dir=work, persistent_context_getter=None)
    first_tools = set(reg.names)
    first_commands = set(reg.command_names())
    assert first_tools and first_commands, (reg.names, reg.command_names())

    stderr = io.StringIO()
    with contextlib.redirect_stderr(stderr):
        register_product_tools(
            reg, work_dir=work, persistent_context_getter=None)
    assert set(reg.names) == first_tools, \
        f"重建前后工具面必须等价: {sorted(set(reg.names) ^ first_tools)}"
    assert set(reg.command_names()) == first_commands, \
        f"重建前后命令面必须等价: {sorted(set(reg.command_names()) ^ first_commands)}"
    assert "重复注册" not in stderr.getvalue(), stderr.getvalue()
    print("✅ /sandbox 重建式重注册（同包替换：工具/命令面等价 + 无重复告警）")


TESTS = [
    test_packs_channel_gets_work_dir,
    test_user_paths_channel_gets_work_dir,
    test_disabled_user_and_agent_packs_skip_quietly,
    test_disabled_product_pack_skips,
    test_assembly_injects_same_contract,
    test_registration_context_has_no_secret_fields,
    test_doc_matches_signature,
    test_builtin_registry_takes_full_tools_config,
    test_internal_tool_conflict_guard_negative,
    test_internal_prefix_guard_negative,
    test_internal_guard_covers_agent_tools,
    test_namespace_rules_and_collision_matrix,
    test_package_ref_parser_and_policy_config,
    test_package_admission_matrix_and_missing_ref,
    test_disabled_internal_external_same_namespace_real_flow,
    test_disabled_product_package_real_flow,
    test_policy_denied_user_agent_pack_not_imported,
    test_model_info_disabled_in_subagent_callback,
    test_callback_filter_unknown_name_fails_visible,
    test_channel_package_scope_disabled_and_catalog_isolated,
    test_admission_strict_failure_not_lock_catalog_and_retry,
    test_strict_product_registration_propagates_registrar_failure,
    test_invalid_package_ref_skips_pack_with_notice,
    test_package_replace_clears_old_commands_and_aliases,
    test_agent_unload_removes_catalog_entries,
    test_package_catalog_user_surfaces_and_completion,
    test_builtin_register_rejects_unknown_kwargs,
    test_product_registration_rebuild_no_duplicate_warning,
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
        print(f"\n注册契约测试失败 {len(failures)}/{len(TESTS)} ❌：{failures}")
        return 1
    print(f"\n注册契约测试全部通过 ✅（{len(TESTS)} 项）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
