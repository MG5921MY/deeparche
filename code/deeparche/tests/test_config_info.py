#!/usr/bin/env python3
"""T8 守卫：F9 可粘贴片段 + `config_info` 配置说明书 + `init` 同源（2026-10-06）。

覆盖（每条都是**机械判据**，不是"读代码觉得对"）：
1. F9：拒绝分支（嵌套/模型更换/名单越界/持久化）的片段**可 `tomllib.loads` 解析**；
2. **片段生成器单源**：`可粘贴配置：` 字面量在源码里**恰好出现一处**
   （拒绝提示与说明书出自同一函数——重复实现即红）；
3. `config_info` 命中：给出节说明 + 片段 + 资产路径 + 生效配置层路径；
4. `config_info` 未命中：**可见失败** + 列出可用主题（不编造）；
5. `config_info` **不读用户配置内容**（哨兵字符串不出现在输出里；只报层路径）；
6. **同源机械断言**：`/config init --examples all` 能产出的示例集 ⊇
   `config_info` 能查到的示例集（两边都经 `example_assets` 定位器）；
7. 缺省路径逐字节不变：不带 `--examples` 的 `/config init` 输出与产物同旧实现；
8. 工具元数据：只读 / risk=low / 无 path_args / topic 必填；**不在**子代理管理族。

隔离：HOME/USERPROFILE/APPDATA 在 import 产品模块前指向临时目录
（不碰开发机真实配置——"只报路径"也要证明路径来自被测环境）。
"""

import contextlib
import io
import os
import re
import sys
import tempfile
import tomllib
from functools import lru_cache
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
sys.path.insert(0, str(Path(__file__).parent))

from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

_FAKE_HOME = tempfile.mkdtemp(prefix="t8_home_")
os.environ["HOME"] = _FAKE_HOME
os.environ["USERPROFILE"] = _FAKE_HOME
os.environ["APPDATA"] = _FAKE_HOME

from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.orch.subagent import render_config_snippet  # noqa: E402
from deeparche.orch.tool_families import SUBAGENT_TOOL_NAMES  # noqa: E402
from deeparche.product.orch.actions.base import CommandContext  # noqa: E402
from deeparche.product.orch.actions.config import run_config  # noqa: E402
from deeparche.product.assets import example_assets as ea  # noqa: E402
from deeparche.product.tools.registry import (  # noqa: E402
    register_product_tools,
)
from deeparche.tests.test_subagent_model_scope import _mgr  # noqa: E402

PASTE_PREFIX = "可粘贴配置：\n"

# 本套件是只读配置说明书测试：资产索引与注册面在一次进程内不可变。
# 503 个节/键查询会重复解析 TOML + 重注册产品工具；缓存只在测试进程内
# 生效，不改变产品实现。work_dir 作为注册键，ExampleAsset 为 frozen。
_REGISTRY_CACHE: dict[str, ToolRegistry] = {}
_ASSET_INDEX = lru_cache(maxsize=None)(ea.index_asset)
_ALL_SECTIONS = lru_cache(maxsize=1)(ea.all_sections)
ea.index_asset = _ASSET_INDEX
ea.all_sections = _ALL_SECTIONS


def _tmp(prefix: str) -> Path:
    return Path(tempfile.mkdtemp(prefix=prefix))


def _registry(work_dir) -> ToolRegistry:
    key = str(Path(work_dir).resolve())
    reg = _REGISTRY_CACHE.get(key)
    if reg is None:
        reg = ToolRegistry()
        register_product_tools(reg, work_dir=key)
        _REGISTRY_CACHE[key] = reg
    return reg


def _info(work_dir, **kw):
    """调用 `config_info`（**经真实注册面**——不是直接调私有实现）。"""
    reg = _registry(work_dir)
    assert reg.has("config_info"), "config_info 未注册（产品工具面）"
    return reg.get("config_info").fn(**kw)


def _run_config(work_dir: Path, arg: str):
    out: list[tuple[str, str]] = []
    ctx = CommandContext(work_dir=str(work_dir))
    ctx.emit = lambda text, level="info": out.append((level, text))
    run_config(ctx, arg)
    return out


def _init_config(work_dir: Path, target: str = "local", *,
                 examples: tuple[str, ...] = ()):
    """bootstrap 初始化（`/config init` 已删除；直接走单源 init_config）。"""
    from deeparche.product.orch.actions.config import init_config
    from deeparche.product.orch.config import resolve_bootstrap_target
    out: list[tuple[str, str]] = []
    resolved = resolve_bootstrap_target(str(work_dir), target, interactive=False)
    init_config(resolved, emit=lambda text, level="info": out.append((level, text)),
                examples=examples)
    return out


# ============================================================
# 1. F9：拒绝分支的片段（机械可验）
# ============================================================

def test_f9_refusal_snippets_parse():
    """创建闸 / 模型更换 被拒 ⇒ 提示里片段可 `tomllib.loads`。

    S2 2026-11-30：`enabled=false` 与 `max_depth` 到顶均返回可粘贴片段；
    `allow_model_change` 关闭分支保留（显式 false 才可达）。
    """
    cases = (
        (_mgr(enabled=False), {}, "subagent", "enabled"),
        (_mgr(max_depth=1, depth=1), {}, "subagent", "max_depth"),
        (_mgr(allow_model_change=False), {"model": "mimo-v9"},
         "subagent", "allow_model_change"),
    )
    for m, kwargs, section, key in cases:
        r = m.run_subagent(task="t", **kwargs)
        assert r.status == "denied", (kwargs, r.status)
        assert PASTE_PREFIX in r.output, r.output
        snippet = r.output.split(PASTE_PREFIX, 1)[1]
        parsed = tomllib.loads(snippet)             # **机械可验**
        node = parsed
        for part in section.split("."):
            node = node[part]
        assert key in node, (kwargs, parsed)
    # 持久化：装配未提供会话管理器 ⇒ 模型**显式**申请仍被拒。此路**无 toml 片段**
    # （装配注入能力，不是配置键）⇒ 只断言"可见拒绝 + 说明成因"。
    # 类型**默认**要求持久化而装配不支持 ⇒ 走降级（不拒），见 test_subagent*。
    r = _mgr({}).run_subagent(task="t", persistent=True)
    assert r.status == "denied", r.status
    assert "持久化不可用" in r.output, r.output
    # 名单越界（T3 路径——同一生成器）
    r = _mgr({"model_allowlist": ["deepo/*"]})._check_model_allowed("mimo", "mimo-v9")
    assert r and PASTE_PREFIX in r, r
    assert "model_allowlist" in tomllib.loads(r.split(PASTE_PREFIX, 1)[1])["subagent"]
    r = _mgr({"model_denylist": ["expensive/*"]})._check_model_allowed(
        "expensive", "big")
    assert "model_denylist" in tomllib.loads(
        r.split(PASTE_PREFIX, 1)[1])["subagent"]
    print("✅ F9：4 类拒绝分支的片段均可 tomllib.loads 解析")


def test_paste_prefix_single_source():
    """片段生成器**单源**：`可粘贴配置：` 字面量在源码里恰好一处（生成器本身）。

    这就是"拒绝提示与 config_info 出自同一函数"的机械证据——重复实现即红。
    """
    pkg = Path(__file__).parent.parent
    hits: list[str] = []
    for f in sorted(pkg.rglob("*.py")):
        if "__pycache__" in f.parts or "tests" in f.parts:
            continue
        if "可粘贴配置：" in f.read_text(encoding="utf-8"):
            hits.append(f.relative_to(pkg).as_posix())
    assert hits == ["orch/subagent_models.py"], (
        "片段前缀必须只在统一生成器里出现一次：", hits)
    # 生成器出口属性：前缀 + 合法 TOML + 指定节
    text = render_config_snippet("subagent", {"allow_model_change": True})
    assert text.startswith(PASTE_PREFIX), text
    assert tomllib.loads(text.split(PASTE_PREFIX, 1)[1]) == {
        "subagent": {"allow_model_change": True}}, text
    print(f"✅ 片段生成器单源（前缀唯一出现于 {hits[0]}）")


# ============================================================
# 2. config_info：命中 / 收窄 / 未命中
# ============================================================

def _answer_of(text: str) -> dict:
    """从说明书文本里取机器可裁判的字段（资产 / 落位）。"""
    out = {"资产": None, "init_落位": None}
    for line in text.splitlines():
        if line.startswith("资产："):
            out["资产"] = line.split("：", 1)[1].split("（", 1)[0]
        if line.startswith("init 落位："):
            out["init_落位"] = line.split("：", 1)[1].split("（", 1)[0]
    return out


def test_config_info_section_answer():
    """`config_info("subagent")`：节说明 + 片段 + 资产路径 + 生效层路径。"""
    work = _tmp("t8_ci_")
    text = _info(work, topic="subagent")
    assert "配置说明书" in text and "[subagent]" in text, text
    # ① 说明来自资产注释（机械派生——不是第二份文案）
    assert "父代理侧 subagent 调用许可" in text, text[:400]
    # ② 可粘贴片段（合法 TOML）
    assert PASTE_PREFIX in text, text
    snippet = text.split(PASTE_PREFIX, 1)[1].split("\n资产：", 1)[0]
    parsed = tomllib.loads(snippet)
    assert parsed["subagent"]["allow_model_change"] is True, parsed
    # ②′ N8-1（T8b 2026-10-06）：片段与后续**元信息行**之间有**空行分隔**
    # （"可粘贴"的边界对人和模型都无歧义——粘贴时不必猜到哪一行结束）。
    # 判据：`资产：` 行前必须是一个空行（否则 `... = false\n资产：` 紧贴）。
    assert "\n\n资产：" in text.split(PASTE_PREFIX, 1)[1], (
        "片段与元信息行之间缺空行（N8-1）："
        + repr(text.split(PASTE_PREFIX, 1)[1][:200]))
    # ③ 资产路径（仓库内 + 包内）
    assert "deeparche.example.toml" in text, text
    assert "仓库内相对路径" in text and "资产实测路径" in text, text
    # ④ 生效配置层路径（只报路径）
    assert "生效配置层：" in text, text
    print("✅ config_info(subagent)：说明 + 片段 + 资产路径 + 生效层路径")


def test_config_info_key_narrowing_and_unknown_key():
    """`key` 收窄到单键；未知 key ⇒ **可见失败** + 列出该节可用键（不编造）。"""
    work = _tmp("t8_ci_key_")
    text = _info(work, topic="subagent", key="allow_model_change")
    assert "key=allow_model_change" in text, text
    snippet = text.split(PASTE_PREFIX, 1)[1].split("\n资产：", 1)[0]
    assert tomllib.loads(snippet)["subagent"]["allow_model_change"] is True
    bad = _info(work, topic="subagent", key="no_such_key")
    assert "未找到键" in bad and "不编造" in bad, bad
    assert "max_depth" in bad, "应列出该节可用键"
    print("✅ key 收窄 + 未知 key 可见失败（列出可用键）")


def test_channel_example_manifest_and_asset():
    """channel.example.toml：reference-only manifest + 资产登记/init/config_info。"""
    from deeparche.product.assets import example_assets as ea
    from deeparche.product.channels import build_channel_registry
    pkg = Path(__file__).parent.parent
    src = pkg / "examples" / "config" / "channel.example.toml"
    text = src.read_text(encoding="utf-8")
    data = tomllib.loads(text)
    ch = data["channel"]
    assert ch["name"] == "example_channel"
    assert ch["enabled"] is False
    assert ch["source"] == "example_channel"
    assert "entry" not in ch and "tools" not in ch, "默认应注释 entry/tools"
    assert "capabilities" not in ch, "capabilities 必须注释（中性模板）"
    assert "# [channel.capabilities]" in text, "应保留注释形态的字段参考"

    # loader/registry：复制为 channel.toml -> manifest 声明；enabled=false
    work = Path(_tmp("t8_ci_channel_"))
    target = work / ".deeparche" / "channels" / "example_channel" / "channel.toml"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(src.read_text(encoding="utf-8"), encoding="utf-8")
    from deeparche.product.manifest import load_manifest
    from deeparche.product.channels import ChannelCapabilities

    pack = load_manifest(target)
    assert pack.kind == "channel" and pack.name == "example_channel"
    assert pack.enabled is False
    cap_raw = pack.section.get("capabilities") or {}
    cap = ChannelCapabilities(roles=tuple(cap_raw.get("roles") or ("controller",)),
                              **{k: v for k, v in cap_raw.items() if k != "roles"})
    assert cap.roles == ("controller",), "未声明时使用渠道默认角色"
    assert cap.approval_presenters == ("local", "bus"), "未声明时使用默认 presenter"
    # enabled=false ⇒ 发现阶段跳过（reference-only，不进可启动注册表）
    reg = build_channel_registry(str(work))
    assert "example_channel" not in reg.names(), reg.names()

    # 资产登记/target/init
    a = ea.asset("channel")
    assert a is not None and a.kind == "channel" and a.default_init is False
    assert a.target == "channels/example_channel/channel.toml"
    assert ea.locate(a) is not None
    work2 = Path(_tmp("t8_ci_channel_init_"))
    out = _init_config(work2, "local", examples=("channel",))
    produced = work2 / ".deeparche" / "channels" / "example_channel" / "channel.toml"
    assert produced.is_file(), (produced, out)
    assert tomllib.loads(produced.read_text(encoding="utf-8"))["channel"]["enabled"] is False

    # config_info(topic=channel) 命中两节
    text = _info(str(work2), topic="channel")
    assert "[channel]" in text, text[:400]
    caps_text = _info(str(work2), topic="channel.capabilities")
    assert "[channel.capabilities]" in caps_text, caps_text[:400]
    print("✅ channel.example：manifest 解析/资产登记/init/config_info 同源")


def test_config_info_extend_contract_channel():
    """`topic=extend`：**扩展契约**通道（自建 agents / tools 的说明书）。

    用户裁定（2026-10-11）：让模型知道"如何自定义 agents/tools 并注册"——信息与扩展契约
    **同源**（包内唯一权威 `code/deeparche/docs/extending.md`），机械派生、不另写一份。
    """
    work = _tmp("t8_ci_ext_")
    idx = _info(work, topic="extend")
    assert "扩展契约" in idx, idx[:300]
    assert "docs/extending.md" in idx.replace("\\", "/"), idx[:300]
    assert "写盘 ≠ 立即生效" in idx, "必须带生效时机边界（防模型以为写完即生效）"
    assert "1. 工具包" in idx, "应列出章节目录"
    # 取章节正文（key = 章节号 / 标题关键词）
    sec = _info(work, topic="extend", key="1")
    assert "register(registry, *, work_dir, tools_config=None)" in sec, sec[:400]
    assert "__init__.py" in sec, "代码级约定（不加 __init__.py）必须在正文里"
    assert "sys.path" in sec, "裸名导入机制必须在正文里"
    sec2 = _info(work, topic="extend", key="生效时机")
    assert "热重载" in sec2, sec2[:300]
    # 未命中章节 ⇒ 可见失败 + 列出可用章节（不编造）
    bad = _info(work, topic="extend", key="不存在的章节zzz")
    assert "未命中" in bad and "可用章节" in bad, bad
    # 主题清单里可发现（否则模型不知道有这个通道）
    assert "extend" in _info(work, topic="not_a_topic_zzz"), "可用主题须含 extend"
    print("✅ config_info(extend)：扩展契约章节（含生效时机边界；未命中不编造）")


def test_config_info_unknown_topic_visible():
    """未知 topic ⇒ 可见失败 + 可用主题清单（不编造答案）。"""
    work = _tmp("t8_ci_bad_")
    text = _info(work, topic="not_a_topic_zzz")
    assert "未命中" in text and "不编造" in text, text
    assert "可用主题" in text, text
    for expect in ("subagent", "tools", "permissions", "models"):
        assert expect in text, (expect, text)
    # topic 空 ⇒ 也可见失败（不抛异常）
    empty = _info(work, topic="")
    assert "topic 必填" in empty, empty
    print("✅ 未知/空 topic：可见失败 + 列出可用主题")


def test_config_info_does_not_read_user_config_content():
    """只读边界：配置里放哨兵字符串 ⇒ 输出**不含**它；最多报层路径。"""
    work = _tmp("t8_ci_sentinel_")
    layer = work / ".deeparche"
    layer.mkdir(parents=True, exist_ok=True)
    sentinel = "SENTINEL_9f3c1d_用户秘密值"
    (layer / "deeparche.toml").write_text(
        f'[agent]\nprovider = "{sentinel}"\n', encoding="utf-8")
    (layer / "permissions.toml").write_text(
        f'[global]\ndeny = ["{sentinel}"]\n', encoding="utf-8")
    for topic in ("subagent", "permissions", "tools", "not_a_topic_zzz"):
        text = _info(work, topic=topic)
        assert sentinel not in text, f"输出泄漏了用户配置内容（topic={topic}）"
        assert str(layer) in text, "应报生效配置层的**路径**"
    print("✅ 只读边界：哨兵不出现在输出（只报层路径）")


def test_config_info_registered_and_not_management_family():
    """注册面：真实 `register_product_tools` 可见；**不在**子代理管理族。"""
    work = _tmp("t8_ci_reg_")
    reg = _registry(work)
    assert "config_info" in reg.names, sorted(reg.names)
    spec = reg.get("config_info")
    assert spec.read_only is True and spec.risk_level == "low", (spec.read_only,
                                                                 spec.risk_level)
    assert tuple(spec.path_args) == (), spec.path_args
    assert "config_info" not in set(SUBAGENT_TOOL_NAMES), "它不是管理族（子代理也应能查）"
    schema = [s for s in reg.list_schemas()
              if s["function"]["name"] == "config_info"][0]["function"]
    assert schema["parameters"]["required"] == ["topic"], schema["parameters"]
    print("✅ 注册面：config_info 可见 · 只读 low · 无 path_args · 非管理族")


# ============================================================
# 3. 同源机械断言（init ⊇ 说明书）
# ============================================================

def test_init_examples_superset_of_config_info():
    """`--init`（examples=all）产出的示例集 ⊇ `config_info` 能查到的示例集。

    "说明书不会指向 init 不认识的资产"——两边都经同一份 `example_assets` 目录：
    逐个 topic 问说明书，取它给出的「资产 / init 落位」，再断言该落位**真的
    出现在 init 产物里**（机械、可复核——不是读代码）。
    """
    work = _tmp("t8_src_")
    out = _init_config(work, "local", examples=("all",))
    assert any(lvl == "info" and "init 完成" in t for lvl, t in out), out
    layer = work / ".deeparche"
    catalog = {a.pkg_rel for a in ea.assets()}
    topics = [s.name for _a, s in ea.all_sections()] + list(ea.kinds())
    cited: dict[str, str] = {}          # 资产 → init 落位
    for topic in topics:
        text = _info(work, topic=topic)
        got = _answer_of(text)
        if got["资产"] is None:
            continue
        assert got["资产"] in catalog, (
            f"说明书指向了目录外的资产：{got['资产']}（topic={topic}）")
        assert got["init_落位"], (topic, text[:300])
        cited[got["资产"]] = got["init_落位"]
    # ① 每个被引用的资产：init 真的产出（文件或目录存在）
    for pkg_rel, target in cited.items():
        produced = layer / target
        assert produced.exists(), (
            f"init 未产出说明书引用的资产 {pkg_rel}（落位 {produced}）")
    # ② 目录里的全部资产都被引到（说明书覆盖面 == init 产出面）
    assert set(cited) == catalog, (sorted(cited), sorted(catalog))
    print(f"✅ 同源：init --examples all ⊇ config_info（{len(cited)} 个资产全命中）")


def test_config_init_default_asset_set():
    """缺省 `--init` 只落两份资产（不带 `--examples` 不追加 agents/tools）。"""
    work = _tmp("t8_def_")
    layer = work / ".deeparche"
    main_tpl = ea.locate_by_name("deeparche.example.toml")
    perm_tpl = ea.locate_by_name("permissions.example.toml")
    assert main_tpl and perm_tpl
    out = _init_config(work, "local")
    assert out == [
        ("ok", f"主配置：已生成 —— {layer / 'deeparche.toml'}"
               f"（模板：{main_tpl}）"),
        ("ok", f"权限：已生成 —— {layer / 'permissions.toml'}"
               f"（模板：{perm_tpl}）"),
        ("info", f"init 完成：新增 2 个 · 保留 0 个"
                 f"（已存在一律不覆盖；配置层：{layer}）"),
    ], out
    produced = sorted(p.relative_to(layer).as_posix()
                      for p in layer.rglob("*") if p.is_file())
    assert produced == ["deeparche.toml", "permissions.toml"], produced
    out2 = _init_config(work, "local")
    assert out2 == [
        ("warn", f"主配置：已存在，未改动 —— {layer / 'deeparche.toml'}"),
        ("warn", f"权限：已存在，未改动 —— {layer / 'permissions.toml'}"),
        ("info", f"init 完成：新增 0 个 · 保留 2 个"
                 f"（已存在一律不覆盖；配置层：{layer}）"),
    ], out2
    print("✅ 缺省 --init 只落两份资产（--examples 才追加示例）")


def test_init_examples_agent_and_tool_land():
    """`--init` examples=agent,tool：开发示例落位且内容同源（可解析）。"""
    work = _tmp("t8_ex_")
    out = _init_config(work, "local", examples=("agent", "tool"))
    assert not [t for lvl, t in out if lvl == "err"], out
    layer = work / ".deeparche"
    agent_toml = layer / "agents/example_agent/agent.toml"
    tool_manifest = layer / "tools/code_index/tool.toml"
    assert agent_toml.is_file() and tool_manifest.is_file(), sorted(
        str(p) for p in layer.rglob("*"))
    parsed = tomllib.loads(agent_toml.read_text(encoding="utf-8"))
    assert parsed["agent"]["name"] == "example_agent", parsed
    assert tomllib.loads(tool_manifest.read_text(encoding="utf-8"))["tool"][
        "name"] == "code_index"
    # 未知类别 ⇒ 可见拒绝（不静默少生成）
    bad = _init_config(_tmp("t8_ex2_"), "local", examples=("ghost",))
    assert bad and bad[0][0] == "err" and "ghost" in bad[0][1], bad
    print("✅ --examples agent,tool 落位 + 未知类别可见拒绝")


# ============================================================
# 4. 真实执行链（脚本化适配器——非单元桩）
# ============================================================

class _ScriptedLLM:
    """脚本化适配器：第 1 轮调 `config_info`，第 2 轮收口（记录每轮输入）。"""

    def __init__(self):
        self.turn = 0
        self.seen: list[str] = []
        self.tool_names: list[str] = []

    def stream(self, messages, tools=None, capabilities=None):
        from deeparche.core.types import StreamEvent as SE, Usage
        self.turn += 1
        self.seen.append("\n".join(
            str(m.get("content", "")) for m in (messages or [])))
        self.tool_names = [((t.get("function") or {}).get("name") or "")
                           for t in (tools or [])]
        if self.turn == 1:
            yield SE(type="tool_call", tool_call={
                "id": "c1", "name": "config_info",
                "arguments": {"topic": "subagent", "key": "allow_model_change"}})
        else:
            yield SE(type="text", delta="已按说明书配置")
        yield SE(type="done", usage=Usage(input_tokens=1, output_tokens=1))


def test_current_truth_no_legacy_model_or_pseudo_keys():
    """当前说明书只讲当前模型：无旧 ordered_append/profiles.code/伪键/HISTORY 指针。"""
    work = _tmp("t8_truth_")
    agent = _info(work, topic="agent")
    key_line = next(
        (ln for ln in agent.splitlines() if ln.startswith("该节键：")), "")
    assert key_line, agent[:400]
    assert "X_mode" not in key_line and "replace" not in key_line, key_line
    assert "ordered_append" not in agent and "findLast" not in agent, agent[:500]
    assert "permissions.rules_mode=extend|replace" in agent, agent[-500:]
    assert "permissions.rules 逐资源匹配、同资源 deny > allow" in agent, agent[-500:]
    assert "跨资源 deny > ask > allow" in agent, agent[-500:]

    missing = _info(work, topic="profiles.code")
    example_lines = [ln for ln in missing.splitlines() if "子节用完整名查询" in ln]
    assert example_lines and "profiles.code" not in example_lines[0], example_lines
    assert "topic=providers.mimo" in example_lines[0], example_lines

    perms = _info(work, topic="permissions")
    assert "HISTORY" not in perms, perms[:500]
    assert "唯一规则表（active）" in perms and "HISTORY" not in perms, perms[:500]
    print("✅ config_info 当前 truth：无旧权限模型 / 无 profiles.code / 无伪键 / 无 HISTORY 指针")


def test_config_info_current_templates_and_ownership():
    """当前模板：active rules、伪键、归属、数组片段、字段级示例。"""
    work = _tmp("t8_templates_")

    agent = _info(work, topic="agent")
    agent_keys = next(ln for ln in agent.splitlines() if ln.startswith("该节键："))
    assert "directories_mode" not in agent_keys, agent_keys

    agents = _info(work, topic="agents", key="directories_mode")
    assert "命中：示例资产" in agents and "directories_mode" in agents, agents[:400]

    cache = _info(work, topic="cache")
    cache_keys = next(ln for ln in cache.splitlines() if ln.startswith("该节键："))
    assert "off" not in cache_keys and "smart" not in cache_keys and "always" not in cache_keys, cache_keys
    assert "keepalive" in cache_keys, cache_keys

    snap = _info(work, topic="snapshot")
    snap_keys = next(ln for ln in snap.splitlines() if ln.startswith("该节键："))
    names = [x.strip() for x in snap_keys.split("：", 1)[1].split(",")]
    assert "false" not in names and len(names) == len(set(names)), snap_keys
    assert {"enabled", "max_file_size", "max_files", "on_failure"} <= set(names), names

    mcp = _info(work, topic="mcp.servers")
    assert "[[mcp.servers]]" in mcp, mcp[:500]
    assert "\n[mcp.servers]\n" not in mcp, mcp[:500]

    perm = _info(work, topic="permissions", key="rules")
    assert 'resource = "fs:**"' in perm, perm[:500]
    for action in ("read", "write", "edit", "grep", "glob"):
        assert f'action = "{action}"' in perm, (action, perm[:500])
    assert "file_*" not in perm, perm[:500]
    assert "shell_execute" not in perm, "active rules 不应包含注释示例"
    assert "rules = [{" in perm or "rules = [" in perm, perm[:500]

    assert "append_suffix" in _info(work, topic="providers.mimo", key="append_suffix")
    assert "timeout" in _info(work, topic="providers.mimo", key="timeout")
    assert "model_denylist" in _info(work, topic="subagent", key="model_denylist")

    ext = _info(work, topic="extend", key="权限")
    for bad in ("builtin_deny", "findLast", "permissions.local", "[profiles", "[global]", "[runtime]"):
        assert bad not in ext, (bad, ext[:800])
    print("✅ config_info 当前模板：active rules / 无伪键 / 归属 / [[mcp.servers]] / 字段级示例")


def test_asset_value_renders_single_assignment():
    """资产内取值只渲染一次 key = value（与可粘贴片段一致）。"""
    work = _tmp("t8_value_")
    reg = _registry(work)
    fn = reg.get("config_info").fn

    perm = fn(topic="permissions", key="rules")
    assert "资产内取值：rules = [{" in perm, perm[:500]
    assert "rules = rules =" not in perm, perm[:500]
    cache = fn(topic="cache", key="keepalive")
    assert '资产内取值：keepalive = "off"' in cache, cache[:500]
    assert "keepalive = keepalive =" not in cache, cache[:500]

    dup = re.compile(r"资产内取值：(?P<key>[^ =\n]+) = (?P=key) =")
    seen: set[tuple[str, str]] = set()
    for a, section in ea.all_sections():
        for key in section.keys:
            marker = (section.name, key.name)
            if marker in seen:
                continue
            seen.add(marker)
            out = fn(topic=section.name, key=key.name)
            assert not dup.search(out), (a.pkg_rel, marker, out[:400])
    print(f"✅ 资产内取值单次赋值（{len(seen)} 个节/键组合）")


def test_config_info_display_page_keys():
    """`config_info(display)` 暴露页大小/缓存页数当前键与默认值。"""
    work = _tmp("t8_display_")
    text = _info(work, topic="display")
    key_line = next(
        (ln for ln in text.splitlines() if ln.startswith("该节键：")), "")
    assert "event_page_size" in key_line, key_line
    assert "event_page_cache_pages" in key_line, key_line
    assert "history_max" in key_line, key_line
    size = _info(work, topic="display", key="event_page_size")
    assert "event_page_size = 100" in size, size[:400]
    cache = _info(work, topic="display", key="event_page_cache_pages")
    assert "event_page_cache_pages = 3" in cache, cache[:400]
    print("✅ config_info(display)：页大小/缓存页数当前键与默认值")


def test_real_loop_drive_config_info():
    """真实 loop 驱动：模型看得见 config_info；工具结果真的回到下一轮输入。"""
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop

    work = _tmp("t8_loop_")
    llm = _ScriptedLLM()
    reg = _registry(work)
    loop = AgentLoop(llm=llm, context=ContextManager("父"), tools=reg)
    events = list(loop.run_stream("我想让子代理换模型，怎么配？"))
    assert "config_info" in llm.tool_names, llm.tool_names
    assert llm.turn == 2, f"应两轮（工具轮 + 收口轮），实际 {llm.turn}"
    fed_back = llm.seen[-1]
    assert "配置说明书" in fed_back, fed_back[:300]
    assert PASTE_PREFIX in fed_back, "统一片段必须原样回到模型输入"
    # key 收窄片段 = 资产内的取值（机械派生——不是编造的"理想值"）
    assert "allow_model_change = true" in fed_back, fed_back[-300:]
    assert "值取自示例资产" in fed_back, fed_back[-300:]
    assert [e for e in events if e.type == "done"], "回合应正常收口"
    print("✅ 真实 loop：config_info 对模型可见且结果回灌（两轮收口）")


if __name__ == "__main__":
    setup_stdout()
    tests = [
        test_config_info_extend_contract_channel,
        test_channel_example_manifest_and_asset,
        test_f9_refusal_snippets_parse,
        test_paste_prefix_single_source,
        test_config_info_section_answer,
        test_config_info_key_narrowing_and_unknown_key,
        test_config_info_unknown_topic_visible,
        test_current_truth_no_legacy_model_or_pseudo_keys,
        test_config_info_current_templates_and_ownership,
        test_asset_value_renders_single_assignment,
        test_config_info_does_not_read_user_config_content,
        test_config_info_registered_and_not_management_family,
        test_init_examples_superset_of_config_info,
        test_config_init_default_asset_set,
        test_init_examples_agent_and_tool_land,
        test_config_info_display_page_keys,
        test_real_loop_drive_config_info,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:      # noqa: BLE001 —— 跑完全部用例再汇总
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nT8 守卫: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nT8 守卫全部通过 ✅（{len(tests)} 项）")
