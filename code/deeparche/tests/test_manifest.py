"""统一清单包加载器测试（批 C1——2026-09-22）。

覆盖：
1. kind 推断：文件名 = kind（tool/agent/channel）；未知 → fail-visible
2. tool 清单契约：entry 必填/格式/文件存在；name 缺省=目录名/非法声明；
   description；enabled（缺省 true / 显式 true / false / 非法 fail-visible）
3. 产品包策略：name_must_equal_dir（用户工具包默认关闭——分发拷贝即用）
4. agent 清单：无 [agent] 节可加载（全默认）；entry 不适用；兄弟节
   （[tools]/[hooks]）经 pack.data 原样透传
5. 通用失败：文件缺失/坏 TOML/[kind] 节非法
6. agent 现行语义锁定（迁移零行为变化）：load_preset 坏 TOML → stderr
   告警 + None；name 缺省 = 目录名；声明 name 优先；未知节 fail-visible
7. 迁移等价：load_tool_registrars 与 registrar_from_pack(load_manifest)
   注册结果一致（产品包通道复用同一实现）

运行：python tests/test_manifest.py
"""

import io
import sys
import tempfile
import contextlib
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.product.manifest import (  # noqa: E402
    KINDS,
    ManifestError,
    kind_of,
    load_manifest,
)


def _pkg(tmp: Path, dirname: str, kind: str, body: str,
         entry_py: str | None = None) -> Path:
    """构造清单包目录（<dir>/<kind>.toml + 可选 entry.py）。"""
    d = tmp / dirname
    d.mkdir(parents=True, exist_ok=True)
    (d / f"{kind}.toml").write_text(body, encoding="utf-8")
    if entry_py is not None:
        (d / "tools.py").write_text(entry_py, encoding="utf-8")
    return d


ENTRY_PY = '''\
def register(registry, *, work_dir, tools_config=None):
    registry.add(name="m_probe", description="探针", fn=lambda: "ok",
                 read_only=True)
'''


def test_kind_inference():
    """kind 推断（文件名 = kind）；未知文件名 fail-visible。"""
    assert KINDS == ("tool", "agent", "channel")
    assert kind_of("a/b/tool.toml") == "tool"
    assert kind_of("x/agent.toml") == "agent"
    assert kind_of("x/CHANNEL.TOML") == "channel"
    try:
        kind_of("x/mystery.toml")
        assert False, "未知清单类型应报错"
    except ManifestError as exc:
        assert "未知清单类型" in str(exc), exc
    print("✅ kind 推断（文件名 = kind；未知 fail-visible）")


def test_tool_contract():
    """tool 清单：entry/name/description/enabled 契约。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # 正常（显式 name + 全字段）
        d = _pkg(root, "pkg-a", "tool",
                 '[tool]\nname = "pkg-a"\ndescription = "测试"\n'
                 'entry = "tools.py:register"\nenabled = true\nlicense = "MIT"\n',
                 ENTRY_PY)
        p = load_manifest(d / "tool.toml")
        assert p.kind == "tool" and p.name == "pkg-a"
        assert p.description == "测试" and p.enabled is True
        assert p.entry == "tools.py:register"
        assert p.entry_path == (d / "tools.py").resolve() or \
            p.entry_path == d / "tools.py"
        assert p.entry_func == "register" and p.dir_name == "pkg-a"
        assert p.section.get("license") == "MIT"  # 专属字段原样保留

        # name 缺省 = 目录名；enabled 缺省 true
        d2 = _pkg(root, "pkg-b", "tool", '[tool]\nentry = "tools.py:register"\n',
                  ENTRY_PY)
        p2 = load_manifest(d2 / "tool.toml")
        assert p2.name == "pkg-b" and p2.enabled is True and p2.description == ""

        # enabled=false 可见（不注册由调用方执行）
        d3 = _pkg(root, "pkg-c", "tool",
                  '[tool]\nentry = "tools.py:register"\nenabled = false\n',
                  ENTRY_PY)
        assert load_manifest(d3 / "tool.toml").enabled is False

        # entry 缺失 / 格式非法（loader 契约）
        for dirname, body, want in (
            ("pkg-noentry", '[tool]\nname = "pkg-noentry"\n', "缺 entry"),
            ("pkg-badfmt", '[tool]\nentry = "tools.py"\n', "entry 格式"),
            ("pkg-nonpy", '[tool]\nentry = "tools.txt:register"\n', "entry 格式"),
        ):
            d4 = _pkg(root, dirname, "tool", body)
            try:
                load_manifest(d4 / "tool.toml")
                assert False, f"{dirname} 应报错"
            except ManifestError as exc:
                assert want in str(exc), f"{dirname}: {exc}"

        # entry 文件存在性：**加载步骤**校验（不在 loader——enabled=false
        # 的包可跳过而不被坏 entry 阻塞）
        from deeparche.product.orch.tools_loader import registrar_from_pack
        d_nofile = _pkg(root, "pkg-nofile", "tool",
                        '[tool]\nentry = "nope.py:register"\n')
        pack_nofile = load_manifest(d_nofile / "tool.toml")   # 格式合法——可加载
        assert pack_nofile.entry_path == d_nofile / "nope.py"
        try:
            registrar_from_pack(pack_nofile)
            assert False, "加载步骤应报 entry 文件不存在"
        except ValueError as exc:
            assert "entry 文件不存在" in str(exc), exc

        # name 非法：非字符串 / 声明为空（不静默回退）
        for dirname, body, want in (
            ("pkg-namenum", '[tool]\nname = 5\nentry = "tools.py:register"\n',
             "name 非法"),
            ("pkg-nameempty", '[tool]\nname = "  "\nentry = "tools.py:register"\n',
             "name 非法"),
        ):
            d5 = _pkg(root, dirname, "tool", body, ENTRY_PY)
            try:
                load_manifest(d5 / "tool.toml")
                assert False, f"{dirname} 应报错"
            except ManifestError as exc:
                assert want in str(exc), f"{dirname}: {exc}"

        # enabled 非法（字符串——此前静默放行 = 漂移点，现 fail-visible）
        d6 = _pkg(root, "pkg-enbad", "tool",
                  '[tool]\nentry = "tools.py:register"\nenabled = "no"\n',
                  ENTRY_PY)
        try:
            load_manifest(d6 / "tool.toml")
            assert False, "enabled 非法应报错"
        except ManifestError as exc:
            assert "enabled 非法" in str(exc), exc

        # 产品包策略：name_must_equal_dir（显式不一致 → fail-visible）
        d7 = _pkg(root, "pkg-dir", "tool",
                  '[tool]\nname = "other"\nentry = "tools.py:register"\n',
                  ENTRY_PY)
        assert load_manifest(d7 / "tool.toml").name == "other"  # 用户包默认允许
        try:
            load_manifest(d7 / "tool.toml", name_must_equal_dir=True)
            assert False, "产品包 name≠目录 应报错"
        except ManifestError as exc:
            assert "必须等于目录名" in str(exc), exc
    print("✅ tool 契约（entry/name/description/enabled + 产品包 name≡目录）")


def test_agent_contract():
    """agent 清单：节可选/entry 不适用/兄弟节透传。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # 无 [agent] 节——可加载（全默认；name = 目录名）
        d = _pkg(root, "plain", "agent", 'other = 1\n')
        p = load_manifest(d / "agent.toml")
        assert p.kind == "agent" and p.section == {} and p.name == "plain"
        assert p.entry == "" and p.entry_path is None and p.entry_func == ""
        # 兄弟节经 data 透传（[tools]/[hooks]——load_preset 依赖）
        d2 = _pkg(root, "full", "agent",
                  '[agent]\nname = "full"\ndescription = "全"\nmode = "primary"\n'
                  '[tools]\npaths = ["tools/a.toml"]\n'
                  '[hooks]\npaths = ["hooks.py:MyHook"]\n')
        p2 = load_manifest(d2 / "agent.toml")
        assert p2.name == "full" and p2.description == "全"
        assert p2.section.get("mode") == "primary"
        assert p2.data.get("tools", {}).get("paths") == ["tools/a.toml"]
        assert p2.data.get("hooks", {}).get("paths") == ["hooks.py:MyHook"]
        # [agent] 节非法（非表）
        d3 = _pkg(root, "bad", "agent", 'agent = 5\n')
        try:
            load_manifest(d3 / "agent.toml")
            assert False, "[agent] 非表应报错"
        except ManifestError as exc:
            assert "节非法" in str(exc), exc
    print("✅ agent 契约（节可选/entry 不适用/兄弟节透传）")


def test_channel_contract():
    """channel 清单：空表可加载（批 C3 外部渠道的契约预留）。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        d = _pkg(root, "feishu", "channel", '[channel]\ndescription = "飞书"\n')
        p = load_manifest(d / "channel.toml")
        assert p.kind == "channel" and p.name == "feishu"
        assert p.description == "飞书" and p.entry_path is None
        # 无 [channel] 节也可（全默认——契约空表）
        d2 = _pkg(root, "webui", "channel", "")
        assert load_manifest(d2 / "channel.toml").name == "webui"
    print("✅ channel 契约（空表可加载——扩展位）")


def test_common_failures():
    """通用失败：文件缺失 / 坏 TOML / 缺 [tool] 节。"""
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        try:
            load_manifest(root / "nope" / "tool.toml")
            assert False, "文件缺失应报错"
        except ManifestError as exc:
            assert "文件不存在" in str(exc), exc
        d = _pkg(root, "badtoml", "tool", "[tool\nbroken")
        try:
            load_manifest(d / "tool.toml")
            assert False, "坏 TOML 应报错"
        except ManifestError as exc:
            assert "清单解析失败" in str(exc) and exc.detail, exc
        d2 = _pkg(root, "nosect", "tool", "other = 1\n")
        try:
            load_manifest(d2 / "tool.toml")
            assert False, "缺 [tool] 节应报错"
        except ManifestError as exc:
            assert "缺 [tool] 节" in str(exc), exc
    print("✅ 通用失败（文件缺失/坏 TOML/缺 [tool] 节——fail-visible）")


def test_agent_preset_semantics_locked():
    """agent 现行语义锁定（迁移零行为变化——load_preset 走统一 loader）。"""
    from deeparche.product.orch.agents import load_preset

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        # 坏 TOML → stderr 告警 + None（容错策略不变）
        bad = root / "broken"
        bad.mkdir()
        (bad / "agent.toml").write_text("not [valid toml", encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            assert load_preset(bad) is None
        assert "预设配置解析失败" in err.getvalue(), err.getvalue()
        # 缺 agent.toml → None（无告警）
        (root / "empty").mkdir()
        assert load_preset(root / "empty") is None
        # name 缺省 = 目录名；声明 name 优先；description 缺省 ""
        d = root / "defaulted"
        d.mkdir()
        (d / "agent.toml").write_text('[agent]\nmode = "all"\n', encoding="utf-8")
        p = load_preset(d)
        assert p is not None and p.name == "defaulted" and p.description == ""
        d2 = root / "declared"
        d2.mkdir()
        (d2 / "agent.toml").write_text(
            '[agent]\nname = "declared"\ndescription = "D"\n', encoding="utf-8")
        p2 = load_preset(d2)
        assert p2 is not None and p2.name == "declared" and p2.description == "D"
        # 未知顶级节（如 [safety]）fail-visible 并跳过（0.50.0 scoped schema）
        d3 = root / "legacy"
        d3.mkdir()
        (d3 / "agent.toml").write_text(
            '[agent]\nname = "legacy"\n[safety]\ndefault_level = "confirm"\n',
            encoding="utf-8")
        err = io.StringIO()
        with contextlib.redirect_stderr(err):
            p3 = load_preset(d3)
        assert p3 is None, "未知节必须 fail-visible（不静默加载）"
        assert "safety" in err.getvalue() and "未知键" in err.getvalue(), \
            err.getvalue()
    print("✅ agent 现行语义锁定（坏 TOML 告警+跳过/name 缺省/未知节 fail-visible）")


def test_migration_equivalence():
    """迁移等价：产品包通道 == 用户工具通道（同一 loader + 同一加载实现）。"""
    from deeparche.product.orch.tools_loader import (
        load_tool_registrars,
        registrar_from_pack,
    )
    from deeparche.core.tools import ToolRegistry

    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp)
        d = _pkg(root, "pkg-eq", "tool",
                 '[tool]\nname = "pkg-eq"\nentry = "tools.py:register"\n',
                 ENTRY_PY)
        # 通道 A：用户工具（spec 解析 + load_manifest + registrar_from_pack）
        reg_a = ToolRegistry()
        for fn in load_tool_registrars(["pkg-eq/tool.toml"], str(root)):
            fn(reg_a, work_dir=str(root), tools_config={})
        # 通道 B：产品包（registry 的调用形态——pack 已加载一次）
        reg_b = ToolRegistry()
        registrar_from_pack(load_manifest(d / "tool.toml"))(
            reg_b, work_dir=str(root))
        assert set(reg_a.names) == set(reg_b.names) == {"m_probe"}, \
            (reg_a.names, reg_b.names)
    print("✅ 迁移等价（两通道同 loader 同加载实现——注册结果一致）")


if __name__ == "__main__":
    tests = [
        test_kind_inference,
        test_tool_contract,
        test_agent_contract,
        test_channel_contract,
        test_common_failures,
        test_agent_preset_semantics_locked,
        test_migration_equivalence,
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
        print(f"\n清单包加载器测试: {len(tests) - failed}/{len(tests)} 通过")
        sys.exit(1)
    print(f"\n清单包加载器测试全部通过 ✅（{len(tests)} 项）")
