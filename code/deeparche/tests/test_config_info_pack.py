#!/usr/bin/env python3
"""W1-1a 守卫：`config_info` 迁入 packs（2026-10-06）。

三条**机械判据**（不是"读代码觉得对"）：
1. **总闸两态**：`[tools] product_packs=true` ⇒ 含 config_info；
   `false` ⇒ 不含，**且其余工具名集合不变**（只少它一个——证明迁入没有连带影响别族）。
2. **描述单源**：pack `tool.toml` 的 `[tool].description` 与**实际注册出的** description
   **逐字相等**（防"清单文案"与"工具文案"两处漂移）。
3. **行为不回归**：迁入后 `config_info(topic=...)` 仍返回片段与生效配置层路径。
4. **pack 自包含**（W1-1c 2026-10-06）：注册出的实现真身住在 `packs/config_info/` 内；
   产品工具面内 `register_config_info_tool` **恰一份**（防"实现留在旧处"/双份漂移）。

隔离：HOME/USERPROFILE/APPDATA 在 import 产品模块前指向临时目录（不碰开发机真实配置）。
"""

import os
import sys
import tempfile
import tomllib
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
sys.path.insert(0, str(Path(__file__).parent))

from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

_FAKE_HOME = tempfile.mkdtemp(prefix="w11a_home_")
os.environ["HOME"] = _FAKE_HOME
os.environ["USERPROFILE"] = _FAKE_HOME
os.environ["APPDATA"] = _FAKE_HOME

from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.product.tools.registry import register_product_tools  # noqa: E402

PACK_TOML = (Path(__file__).resolve().parent.parent
             / "product" / "tools" / "packs" / "config_info" / "tool.toml")
PACK_DIR = PACK_TOML.parent
WORKSPACE_TOML = (PACK_DIR.parent / "workspace_scaffold" / "tool.toml")
_TOOLS_DIR = PACK_DIR.parent.parent          # product/tools（判据 4 的扫描面）


def _reg(tmp: Path, packs: bool) -> ToolRegistry:
    reg = ToolRegistry()
    register_product_tools(reg, work_dir=str(tmp),
                           tools_config={"product_packs": packs})
    return reg


def test_gate_on_includes_config_info():
    with tempfile.TemporaryDirectory(prefix="w11a_on_") as td:
        names = set(_reg(Path(td), True).names)
        assert "config_info" in names, f"总闸开：应含 config_info；实际 {sorted(names)}"


def test_gate_off_excludes_only_config_info():
    with tempfile.TemporaryDirectory(prefix="w11a_off1_") as t1, \
            tempfile.TemporaryDirectory(prefix="w11a_off2_") as t2:
        on = set(_reg(Path(t1), True).names)
        off = set(_reg(Path(t2), False).names)
        assert "config_info" not in off, (
            f"总闸关：不应含 config_info（内联旁路未删干净？）；实际 {sorted(off)}")
        # 总闸管的是"全部产品 packs" ⇒ 关掉时消失的应是 config_info + 其余产品 pack
        # （这正是迁入的意义：config_info 从"总闸之外"变成"受总闸管辖"）
        # 2026-10-10（P3）：新增 goal pack（6 个工具）——它同样受总闸管辖 ⇒ 期望集随之扩大。
        # 2026-10-11：goal 增 `goal_update`（修改正文；锁定态拒绝）⇒ 7 个工具。
        # 2026-11-02（PLAN-000084 Task 2）：feishu_notify 扩为 3 工具。
        # 2026-12-30：新增 session_view pack（1 工具）——受总闸管辖。
        assert on - off == {"config_info", "code_index", "feishu_send",
                            "feishu_send_media", "feishu_targets",
                            "workspace_scaffold", "goal_set", "goal_status",
                            "goal_pause", "goal_resume", "goal_done",
                            "goal_update", "tools_audit", "hot_reload",
                            "session_view"}, (
            f"总闸应恰好影响产品 pack 的全部工具；实际多减 {sorted(on - off)}"
            f" / 多出 {sorted(off - on)}")
        # 能力命令**与能力面同开关**：goal pack 自持 `/goal`（与 /skills /mcp 同族）
        # ⇒ 总闸关时命令也应消失（不留"命令在、能力不在"的悬空面）。
        cmd_on = {c.name for c in _reg(Path(t1), True).list_commands()}
        cmd_off = {c.name for c in _reg(Path(t2), False).list_commands()}
        assert "/goal" in cmd_on, f"goal pack 应自持 /goal：{sorted(cmd_on)}"
        assert "/goal" not in cmd_off, \
            f"总闸关时 /goal 应一并消失（能力面同开关）：{sorted(cmd_off)}"


def test_manifest_description_is_single_source():
    manifest = tomllib.loads(PACK_TOML.read_text(encoding="utf-8"))
    desc_manifest = manifest["tool"]["description"]
    with tempfile.TemporaryDirectory(prefix="w11a_desc_") as td:
        reg = _reg(Path(td), True)
        desc_runtime = reg._tools["config_info"].description
    assert desc_manifest == desc_runtime, (
        "pack tool.toml 描述与注册出的描述不一致（两处文案漂移）\n"
        f"  manifest: {desc_manifest[:60]!r}\n  runtime : {desc_runtime[:60]!r}")


def test_capability_description_contracts():
    """能力发现描述必须写清 use / do-not-use / 副作用（OUT-000116）。"""
    manifest = tomllib.loads(PACK_TOML.read_text(encoding="utf-8"))
    desc = manifest["tool"]["description"]
    for phrase in ("何时使用", "何时不要使用", "/config show|list",
                   "/config set|unset", "workspace_scaffold",
                   "deeparche config init"):
        assert phrase in desc, f"config_info 描述缺 {phrase!r}: {desc}"
    assert "/config init" not in desc, "config_info 不得再指向 /config init"

    ws_manifest = tomllib.loads(WORKSPACE_TOML.read_text(encoding="utf-8"))
    ws_desc = ws_manifest["tool"]["description"]
    for phrase in ("仅在用户明确要求新建工作区", "不要用于", "不安装依赖",
                   "不运行测试", "不修改全局配置", "不覆盖已存在目录"):
        assert phrase in ws_desc, f"workspace_scaffold 描述缺 {phrase!r}: {ws_desc}"
    with tempfile.TemporaryDirectory(prefix="w11a_ws_desc_") as td:
        reg = _reg(Path(td), True)
        assert reg._tools["workspace_scaffold"].description == ws_desc.strip()
    print("✅ 能力描述契约（config_info use/do-not-use · workspace 显式调用/副作用）")


def test_still_queryable_after_move():
    with tempfile.TemporaryDirectory(prefix="w11a_q_") as td:
        reg = _reg(Path(td), True)
        out = reg._tools["config_info"].fn(topic="subagent")
    assert isinstance(out, str) and out.strip(), "查询应返回非空文本"
    assert ("生效配置层" in out) or ("可粘贴配置" in out), (
        f"迁入后说明书内容不回归；实际前 200 字: {out[:200]!r}")
    assert "ordered_append" not in out and "profiles.code" not in out, (
        f"当前说明书不得含旧权限模型/旧主题；实际: {out[-500:]!r}")
    assert "HISTORY" not in out, f"当前说明书不得含 HISTORY 指针: {out[:500]!r}"


def test_implementation_lives_inside_pack():
    """判据 4a：注册出的实现真身在 pack 目录内（看真身，不看注释/声明）。

    机械依据：`ToolDef.fn` 就是实现里的闭包 ⇒ `__code__.co_filename` 即实现
    文件路径。实现留在旧处（或经兼容壳再导出）⇒ 本断言红。
    """
    with tempfile.TemporaryDirectory(prefix='w11c_impl_') as td:
        fn = _reg(Path(td), True)._tools['config_info'].fn
    impl = Path(fn.__code__.co_filename).resolve()
    assert impl.parent == PACK_DIR.resolve(), (
        f'pack 自包含：实现真身应住在 {PACK_DIR}；实际 {impl}')


def test_single_implementation_inside_pack():
    """判据 4b：`register_config_info_tool` 在产品工具面内恰好一份且在 pack 内。

    防两类回归：① 旧路径残留双份；② 实现被搬回 `product/tools/` 根（pack 不再
    自包含）。判据 4a 管"注册出来的是谁"，本判据管"还存在几份"。
    """
    hits = sorted(
        p.relative_to(_TOOLS_DIR).as_posix()
        for p in _TOOLS_DIR.rglob('*.py')
        if p.name != '__init__.py'
        and 'def register_config_info_tool' in p.read_text(encoding='utf-8'))
    expected = [(PACK_DIR / 'config_info_tool.py')
                .relative_to(_TOOLS_DIR).as_posix()]
    assert hits == expected, f'实现应恰好一份且在 pack 内 {expected}；实际命中 {hits}'


if __name__ == "__main__":
    test_gate_on_includes_config_info()
    test_gate_off_excludes_only_config_info()
    test_manifest_description_is_single_source()
    test_capability_description_contracts()
    test_still_queryable_after_move()
    test_implementation_lives_inside_pack()
    test_single_implementation_inside_pack()
    print("test_config_info_pack: 全部通过 ✅")
