"""用户工具配置加载测试（2026-08-18 v2——tool.toml 目录包方案）。

覆盖：
- spec 校验（仅 .toml——旧 .py 形式统一格式拒绝）
- manifest 解析（[tool] 节/entry 必填/name 缺省 = 目录名/TOML 错误）
- entry 相对 manifest 目录（包内自包含——辅助模块相对导入）
- 路径解析链（work_dir 第一 → 用户级配置目录第二 → 绝对/~ → 全无
  ToolPathNotFound）
- 加载成功（回调注入函数可调用——文件内 register 装饰器写法）
- 错误路径（manifest 缺失→警告跳过 / 模块执行失败/函数不存在/不可调用
  →显式报错）
- 模块隔离前缀（_dach_tool_）

运行：python tests/test_tools_loader.py
"""

import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

from deeparche.product.orch.tools_loader import (
    ToolPathNotFound,
    load_tool_registrars,
    resolve_tool_path,
)


GOOD_TOOL_PY = '''\
"""用户工具包入口（tools.py——entry 指向）。"""
import helpers  # 包内辅助模块（相对导入——entry 模块已注册 sys.modules）


def register(registry, *, work_dir, tools_config=None):
    """回调注入——复用装饰器 + add 双路径演示。"""

    @registry.register(name="t_echo", description="回显",
                       read_only=True)
    def t_echo(text: str) -> str:
        """回显。
        Args:
            text: 文本
        """
        return text

    registry.add(name="t_ping", description="ping",
                 fn=lambda: helpers.pong(), read_only=True)
'''


GOOD_HELPERS_PY = '''\
"""包内辅助模块（相对导入验证）。"""


def pong() -> str:
    return "pong"
'''


def make_package(tmp: Path, pkg_name: str = "my-tool") -> Path:
    """构造 tool.toml 目录包（manifest + entry + 辅助模块）。"""
    pkg = tmp / pkg_name
    pkg.mkdir(parents=True, exist_ok=True)
    (pkg / "tool.toml").write_text(
        f'[tool]\nname = "{pkg_name}"\ndescription = "测试工具包"\n'
        'entry = "tools.py:register"\nlicense = "MIT"\nversion = "1.0.0"\n',
        encoding="utf-8")
    (pkg / "tools.py").write_text(GOOD_TOOL_PY, encoding="utf-8")
    (pkg / "helpers.py").write_text(GOOD_HELPERS_PY, encoding="utf-8")
    return pkg


def test_spec_validation():
    """spec 格式校验（仅 .toml——旧 .py 形式统一拒绝——非 toml/非 str）。"""
    tmp = Path(tempfile.mkdtemp(prefix="tl_"))
    for bad in ["my_tools.py:register", "a.txt", "no-ext", 123, ""]:
        try:
            load_tool_registrars([bad], str(tmp))
            assert False, f"应拒绝 spec: {bad!r}"
        except ValueError as exc:
            assert "tool.toml" in str(exc), f"错误应指明 manifest 格式: {exc}"
    print("✅ spec 校验（仅 .toml manifest——旧 .py 形式统一拒绝）")


def test_path_resolution_chain():
    """路径解析链：work_dir 第一 → 用户级目录第二 → 绝对/~ 展开 → 全无报错。"""
    tmp = Path(tempfile.mkdtemp(prefix="tl_"))
    work = tmp / "work"
    user = tmp / "user"
    work.mkdir()
    user.mkdir()

    # ① work_dir 命中（第一基准）
    make_package(work, "pkg-a")
    assert resolve_tool_path("pkg-a/tool.toml", str(work),
                             [str(user)]) == work / "pkg-a" / "tool.toml"

    # ② work_dir 无 → 用户级目录命中（第二基准——"相对用户级 toml"意图）
    make_package(user, "pkg-b")
    assert resolve_tool_path("pkg-b/tool.toml", str(work),
                             [str(user)]) == user / "pkg-b" / "tool.toml"

    # ③ 绝对路径
    pkg = make_package(tmp, "pkg-c")
    assert resolve_tool_path(str(pkg / "tool.toml"), str(work)) == \
        pkg / "tool.toml"

    # ④ 本地级目录（extra_dirs 首项）命中——"相对 toml 所在目录"语义
    local = tmp / "local"   # 模拟 .deeparche/（本地级 toml 目录）
    local.mkdir()
    make_package(local, "pkg-local")
    assert resolve_tool_path("pkg-local/tool.toml", str(work),
                             [str(local), str(user)]) == \
        local / "pkg-local" / "tool.toml"

    # ⑤ 全部不存在 → ToolPathNotFound（显式列出全部尝试位置）
    try:
        resolve_tool_path("nope/tool.toml", str(work), [str(local), str(user)])
        assert False, "应报错"
    except ToolPathNotFound as exc:
        assert str(work) in str(exc) and str(user) in str(exc), str(exc)
    print("✅ 路径解析链（work_dir→本地级→用户级→绝对→全无 ToolPathNotFound）")


def test_manifest_parsing():
    """manifest 解析：entry 必填/name 缺省 = 目录名/TOML 错误。

    批 C1（2026-09-22）：解析/校验已收口到统一清单 loader
    （`product/manifest/loader.py::load_manifest`）——本测试改经该入口
    （断言语义不变：注册结果与错误可见性一致）。
    """
    from deeparche.product.manifest import load_manifest
    tmp = Path(tempfile.mkdtemp(prefix="tl_"))

    # 正常：显式 name
    pkg = make_package(tmp, "pkg-explicit")
    pack = load_manifest(pkg / "tool.toml")
    assert pack.name == "pkg-explicit" and pack.entry == "tools.py:register"
    assert pack.section.get("license") == "MIT"
    assert pack.section.get("version") == "1.0.0"

    # name 缺省 = 目录名
    pkg2 = tmp / "pkg-default"
    pkg2.mkdir()
    (pkg2 / "tool.toml").write_text('[tool]\nentry = "tools.py:register"\n',
                                    encoding="utf-8")
    pack2 = load_manifest(pkg2 / "tool.toml")
    assert pack2.name == "pkg-default" and pack2.entry == "tools.py:register"

    # entry 缺失
    pkg3 = tmp / "pkg-noentry"
    pkg3.mkdir()
    (pkg3 / "tool.toml").write_text('[tool]\nname = "x"\n', encoding="utf-8")
    try:
        load_manifest(pkg3 / "tool.toml")
        assert False, "entry 缺失应报错"
    except ValueError as exc:
        assert "entry" in str(exc)

    # TOML 解析错误
    pkg4 = tmp / "pkg-badtoml"
    pkg4.mkdir()
    (pkg4 / "tool.toml").write_text("[tool\nbroken", encoding="utf-8")
    try:
        load_manifest(pkg4 / "tool.toml")
        assert False, "TOML 错误应报错"
    except ValueError as exc:
        assert "解析失败" in str(exc)

    # 缺 [tool] 节
    pkg5 = tmp / "pkg-nosect"
    pkg5.mkdir()
    (pkg5 / "tool.toml").write_text("other = 1\n", encoding="utf-8")
    try:
        load_manifest(pkg5 / "tool.toml")
        assert False, "缺 [tool] 节应报错"
    except ValueError as exc:
        assert "[tool]" in str(exc)
    print("✅ manifest 解析（统一 loader——entry 必填/缺省名/TOML 错误/缺节）")


def test_load_and_register():
    """加载成功：entry 相对 manifest 目录 + 辅助模块相对导入 + 双路径注册。"""
    from deeparche.core.tools import ToolRegistry
    tmp = Path(tempfile.mkdtemp(prefix="tl_"))
    pkg = make_package(tmp, "pkg-ok")

    registrars = load_tool_registrars(["pkg-ok/tool.toml"], str(tmp))
    assert len(registrars) == 1
    reg = ToolRegistry()
    registrars[0](reg, work_dir=str(tmp))  # 回调注入（装配处行为）
    assert "t_echo" in reg.names and "t_ping" in reg.names
    assert reg.execute("t_echo", {"text": "hi"}) == "hi"
    assert reg.execute("t_ping", {}) == "pong", "辅助模块相对导入应工作"
    assert reg.get("t_echo").read_only is True, "元数据透传"
    print("✅ 加载+注册（manifest→entry 相对解析→辅助模块导入→装饰器/add 双路径）")


def test_error_paths():
    """错误路径：manifest 缺失（警告跳过）/模块执行失败/函数不存在/不可调用。"""
    import warnings
    tmp = Path(tempfile.mkdtemp(prefix="tl_"))

    # manifest 不存在：警告 + 跳过（OUT-000307——不阻断其他 spec）
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        regs = load_tool_registrars(["ghost/tool.toml"], str(tmp))
    assert regs == [], f"缺失 spec 应被跳过: {regs!r}"
    assert any("已跳过不可用工具包" in str(w.message) for w in caught), \
        [str(w.message) for w in caught]

    # entry 文件不存在（manifest 存在但 entry 缺失）
    pkg = tmp / "pkg-noentryfile"
    pkg.mkdir()
    (pkg / "tool.toml").write_text('[tool]\nentry = "nope.py:register"\n',
                                   encoding="utf-8")
    try:
        load_tool_registrars(["pkg-noentryfile/tool.toml"], str(tmp))
        assert False
    except ValueError as exc:
        assert "entry 文件不存在" in str(exc)

    # 模块执行失败（模块级异常）
    pkg2 = tmp / "pkg-badmod"
    pkg2.mkdir()
    (pkg2 / "tool.toml").write_text('[tool]\nentry = "tools.py:register"\n',
                                    encoding="utf-8")
    (pkg2 / "tools.py").write_text("raise RuntimeError('boom')\n",
                                   encoding="utf-8")
    try:
        load_tool_registrars(["pkg-badmod/tool.toml"], str(tmp))
        assert False
    except ValueError as exc:
        assert "执行失败" in str(exc)

    # 函数不存在
    pkg3 = tmp / "pkg-nofn"
    pkg3.mkdir()
    (pkg3 / "tool.toml").write_text('[tool]\nentry = "tools.py:register"\n',
                                    encoding="utf-8")
    (pkg3 / "tools.py").write_text("x = 1\n", encoding="utf-8")
    try:
        load_tool_registrars(["pkg-nofn/tool.toml"], str(tmp))
        assert False
    except ValueError as exc:
        assert "不存在" in str(exc)

    # 不可调用
    pkg4 = tmp / "pkg-notcall"
    pkg4.mkdir()
    (pkg4 / "tool.toml").write_text('[tool]\nentry = "tools.py:register"\n',
                                    encoding="utf-8")
    (pkg4 / "tools.py").write_text("register = 42\n", encoding="utf-8")
    try:
        load_tool_registrars(["pkg-notcall/tool.toml"], str(tmp))
        assert False
    except ValueError as exc:
        assert "可调用" in str(exc)
    print("✅ 错误路径（manifest 缺失警告跳过；entry/模块/函数/可调用显式报错）")


def test_reload_freshness():
    """2026-09-15（D2）：重载真正加载新代码——entry 与辅助模块。

    背景：entry 每次 exec 全新执行（本就生效）；辅助模块此前滞留
    sys.modules 缓存——改了不生效（假热重载）——本测试锁定缓存清理。
    另验：包**外**模块不受清理影响（只清本包目录）。
    """
    import importlib.util as _ilu
    from deeparche.core.tools import ToolRegistry

    tmp = Path(tempfile.mkdtemp(prefix="tl_reload_"))
    pkg = make_package(tmp, "pkg-reload")
    specs = ["pkg-reload/tool.toml"]

    # 包外模块（防误清——应在清理范围之外保留）
    outside = tmp / "outside_mod.py"
    outside.write_text("MARK = 'outside'\n", encoding="utf-8")
    _spec = _ilu.spec_from_file_location("tl_outside_mod", outside)
    _mod = _ilu.module_from_spec(_spec)
    sys.modules["tl_outside_mod"] = _mod
    _spec.loader.exec_module(_mod)

    reg = ToolRegistry()
    for r in load_tool_registrars(specs, str(tmp)):
        r(reg, work_dir=str(tmp))
    assert reg.execute("t_ping", {}) == "pong", "基线（v1 辅助模块）"

    # ① 辅助模块改动 → 重载 → 新行为生效（缓存清理）
    (pkg / "helpers.py").write_text(
        'def pong() -> str:\n    return "pong-v2"\n', encoding="utf-8")
    for r in load_tool_registrars(specs, str(tmp)):
        r(reg, work_dir=str(tmp))
    assert reg.execute("t_ping", {}) == "pong-v2", \
        "辅助模块改动应生效（包内模块缓存清理）"

    # ② entry 改动 → 重载 → 新行为生效
    (pkg / "tools.py").write_text(
        GOOD_TOOL_PY.replace("return text", 'return text + "-v2"'),
        encoding="utf-8")
    for r in load_tool_registrars(specs, str(tmp)):
        r(reg, work_dir=str(tmp))
    assert reg.execute("t_echo", {"text": "hi"}) == "hi-v2", \
        "entry 改动应生效"

    # ③ 包外模块未被清理
    assert "tl_outside_mod" in sys.modules, "包外模块不应被清理"
    print("✅ 重载新鲜度（entry + 辅助模块生效；包外模块不受影响）")


def test_stamp_user_scope():
    """2026-09-15：stamp_user_scope——新注册工具盖 scope="user"（热重载
    注销归属）；用户在 register/add 显式声明的 scope 保持不变。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.product.orch.tools_loader import stamp_user_scope

    reg = ToolRegistry()

    def _r(r, *, work_dir, tools_config=None):
        assert work_dir, "stamp_user_scope 应原样透传装配期事实"
        r.add(name="s_a", description="a", fn=lambda: "a")
        r.add(name="s_b", description="b", fn=lambda: "b", scope="session")

    for fn in stamp_user_scope([_r]):
        fn(reg, work_dir=".", tools_config={})
    assert reg._tools["s_a"].scope == "user", "默认 scope 应盖为 user"
    assert reg._tools["s_b"].scope == "session", "显式 scope 优先（不覆盖）"
    print("✅ 归属戳记（user——显式 scope 不覆盖）")


def test_module_isolation():
    """模块隔离前缀（_dach_tool_）——本次加载新增且与 hooks 前缀区分。"""
    import sys as _sys
    tmp = Path(tempfile.mkdtemp(prefix="tl_"))
    make_package(tmp, "pkg-iso")
    before = [n for n in _sys.modules if n.startswith("_dach_tool_")]
    load_tool_registrars(["pkg-iso/tool.toml"], str(tmp))
    after = [n for n in _sys.modules if n.startswith("_dach_tool_")]
    assert len(after) == len(before) + 1, f"应新增 1 个模块: {after}"
    hook_prefixes = [n for n in _sys.modules if n.startswith("_dach_hook_")]
    assert all(n not in hook_prefixes for n in after), "与 hooks 前缀区分"
    print("✅ 模块隔离（_dach_tool_ 前缀——本次加载新增——与 hooks 区分）")


if __name__ == "__main__":
    test_spec_validation()
    test_path_resolution_chain()
    test_manifest_parsing()
    test_load_and_register()
    test_error_paths()
    test_reload_freshness()
    test_stamp_user_scope()
    test_module_isolation()
    print("\n全部 tools 加载测试通过 ✅")
