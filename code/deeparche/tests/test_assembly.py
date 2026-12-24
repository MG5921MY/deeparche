#!/usr/bin/env python3
"""
装配层测试（2026-08-06——第三轮行为验证固化：assemble_session 配置组合）。

覆盖：
- 预设组合：[agents] 内联 + agents/ 目录 + code 自动注册（三源合并）
- 子代理：execution_mode 解析 / subagent_tool_register 回调 / manager 关联
- 媒体能力：capabilities/media_exts 传入 loop
- wait_policy 透传（detach/wait_all）
- 缓存红线：同配置两次装配 system 字节一致

运行：python tests/test_assembly.py
"""

import os
import shutil
import sys
import tempfile
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import (  # 导入即钉扎临时根（.tmp/scratch/）
    setup_stdout, scratch_path,
)
from deeparche.tests._config_fixture import write_config

from deeparche.llm.constants import (
    DEFAULT_MAX_RETRIES as _DEFAULT_MAX_RETRIES,
)
from deeparche.llm.constants import (
    DEFAULT_TIMEOUT_S as _DEFAULT_TIMEOUT_S,
)
from deeparche.product.orch.agents import AgentPreset, load_preset
from deeparche.product.orch.assembly import AssemblyConfig, assemble_session
from deeparche.product.orch.config import SessionOverrides as _SessionOverrides


def write(work: str, rel: str, content: str) -> None:
    path = os.path.join(work, rel)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        f.write(content)


def make_preset(name="build"):
    """最小 AgentPreset（agent_tools_view/装配需要的字段）。"""
    return AgentPreset(name=name, description="", mode="all")


def make_config(work: str, wait_policy: str = "wait_all",
                subagent_register=None) -> AssemblyConfig:
    """最小装配配置（mock 供应商——不解析真实凭证）。"""
    toml_config = {
        "tools": {"media": {"media_exts": ["png", "jpg"]}},
        # Wave2：装配层行为测试不测 git 快照；显式关闭 baseline 子进程。
        # 快照/回滚真实语义由 test_revert 保留。
        "snapshot": {"enabled": False},
    }
    write(work, ".deeparche/deeparche.toml", "")
    write(work, "agents/research/agent.toml",
          '[agent]\nname = "research"\ndescription = "检索"\n'
          'mode = "all"\nexecution_mode = "auto"\n')
    # 倾向层提示词 = system.md 文件（2026-09-15：此前夹具写 [prompt] 死键——
    # 该节不被解析；改为真机制并加断言）
    write(work, "agents/research/system.md", "你是检索助手。")
    _research = load_preset(Path(work) / "agents" / "research")
    assert _research is not None
    active_spec = type("S", (), {
        "protocol": "compatible", "id": "mock", "base_url": "https://x",
        "api_key": "${MOCK_KEY}", "models": None, "pricing": "x",
        "append_suffix": True, "headers": {},
        # R1 尾巴 2026-09-16：连接细节键（装配映射读取）
        "timeout": _DEFAULT_TIMEOUT_S, "max_retries": _DEFAULT_MAX_RETRIES,
        "display": "mock"})()
    return AssemblyConfig(
        work_dir=work,
        toml_config=toml_config,
        args=type("A", (), {
            "thinking": True, "thinking_effort": None,
            "image": None, "audio": None, "video": None,
        })(),
        # 会话级显式覆盖（2026-09-13 重设计——原先经 args 传递）
        overrides=_SessionOverrides(max_turns=5, compact_soft=0.5,
                                    compact_hard=0.8, compact_force=0.9,
                                    compact_tail=16384),
        active_spec=active_spec,
        api_key="mock-key",
        start_model="mock-model",
        pricing=None,
        wait_policy=wait_policy,
        media_exts=frozenset({"png", "jpg"}),
        tools_cfg={"media": {"media_exts": ["png", "jpg"]}},
        prompts_cfg={},
        safety_cfg={},
        register_tools=lambda registry: None,  # 无内置工具（纯装配验证）
        subagent_tool_register=subagent_register,
        tools_description_base="tools-desc",
        presets={"research": _research, "code": make_preset("code")},
        default_preset=make_preset("code"),
        start_preset_name="code",
        start_preset=make_preset("code"),
        agent_prompt_text="",
        framework_prompt="",
    )


# ============================================================
# 1. 预设组合（三源合并）
# ============================================================

def test_subagent_configs_merge():
    """子代理配置：agents/ 目录预设（mode=all）——唯一来源。"""
    work = tempfile.mkdtemp(prefix="asm_")
    try:
        cfg = make_config(work)
        result = assemble_session(cfg)
        # agents/research（mode=all）
        assert "research" in result.subagent_configs
        # code（内置预设 mode=all）——全工具继承
        assert "code" in result.subagent_configs
        # 解析字段
        research = result.subagent_configs["research"]
        assert research.execution_mode == "auto"
        # system.md 加载（真机制——倾向层提示词文件）
        from deeparche.product.orch.agents import load_preset
        _preset = load_preset(Path(work) / "agents" / "research")
        assert _preset is not None and _preset.system_prompt == "你是检索助手。", \
            _preset
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 预设组合（toml + 目录 + code 三源合并）")


def test_preset_passthrough():
    """目录预设 → 子代理配置透传（2026-08-19 P3' 关联：max_depth 已移除——
    透传通道保留 execution_mode/persistent 等——预设两通道对称）。"""
    from deeparche.product.orch.agents import load_preset, preset_to_subagent_config
    work = tempfile.mkdtemp(prefix="asm_")
    try:
        # 目录预设配 execution_mode/persistent → 子代理配置生效
        write(work, "agents/mode1/agent.toml",
              '[agent]\nname = "mode1"\ndescription = "模式"\n'
              'mode = "all"\nexecution_mode = "async"\npersistent = true\n')
        p1 = load_preset(Path(work) / "agents" / "mode1")
        assert p1 is not None and p1.execution_mode == "async"
        sc1 = preset_to_subagent_config(p1)
        assert sc1.execution_mode == "async", "execution_mode 应透传"
        assert sc1.persistent is True, "persistent 应透传"

        # 未配 → 默认（auto/False——与内联节缺省一致）
        write(work, "agents/mode0/agent.toml",
              '[agent]\nname = "mode0"\ndescription = "未配"\n'
              'mode = "all"\n')
        p2 = load_preset(Path(work) / "agents" / "mode0")
        sc2 = preset_to_subagent_config(p2)
        assert sc2.execution_mode == "auto", "未声明 → 默认 auto"
        assert sc2.persistent is True, "未声明 → 默认 True（2026-10-19 用户裁定）"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 预设透传（execution_mode/persistent 生效/缺省默认）")


# ============================================================
# 2. 子代理管理器 + 注册回调
# ============================================================

def test_subagent_manager_and_callback():
    """subagent_tool_register 回调被调用 + manager 关联 + 配额。"""
    work = tempfile.mkdtemp(prefix="asm_")
    try:
        called = []
        def register_cb(registry, manager):
            called.append((registry, manager))
        cfg = make_config(work, subagent_register=register_cb)
        result = assemble_session(cfg)
        assert called, "注册回调应被调用"
        assert called[0][1] is result.subagent_mgr, "manager 应关联"
        assert result.subagent_mgr is not None
        # 配额默认（2026-09-13 默认开放；2026-10-19 用户裁定 max_concurrent=0=不限）
        assert result.subagent_policy["max_concurrent"] == 0
        assert result.subagent_policy["max_total"] == 0
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 子代理回调 + manager 关联 + 配额")


def test_subagent_disabled_keeps_manager_and_tools():
    """S2 enabled=false：manager/gate 仍构造；subagent 工具仍注册（创建闸
    在调用期）；包/命令面由 [tools.policy] 决定。"""
    from deeparche.builtin.subagent_tool import register_subagent_tool

    work = tempfile.mkdtemp(prefix="asm_off_")
    try:
        cfg = make_config(
            work,
            subagent_register=lambda reg, mgr: register_subagent_tool(reg, mgr))
        cfg.toml_config["subagent"] = {"enabled": False}
        result = assemble_session(cfg)
        assert result.subagent_mgr is not None, "enabled=false 仍须有 manager/gate"
        assert result.subagent_policy["enabled"] is False
        assert "subagent" in result.loop.tools.names, result.loop.tools.names
        assert "subagent_list" in result.loop.tools.names, result.loop.tools.names
        assert "/subagent-cancel" in result.loop.tools.command_names(), \
            "包命令应随包注册"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ enabled=false：manager/gate 在 + 工具/命令在（调用期拒绝）")


# ============================================================
# 3. 媒体能力 + wait_policy 透传
# ============================================================

def test_capabilities_and_wait_policy():
    """capabilities/media_exts 传入 loop + wait_policy 透传。"""
    work = tempfile.mkdtemp(prefix="asm_")
    try:
        cfg = make_config(work, wait_policy="detach")
        result = assemble_session(cfg)
        assert result.loop.wait_policy == "detach", "wait_policy 应透传"
        # 媒体能力（media_exts 进 loop.capabilities）
        caps = result.loop.capabilities or {}
        assert "png" in caps.get("media_exts", set()) or \
            caps.get("media_exts") == frozenset({"png", "jpg"}), caps
        # detach 对照
        cfg2 = make_config(work, wait_policy="wait_all")
        result2 = assemble_session(cfg2)
        assert result2.loop.wait_policy == "wait_all"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 媒体能力 + wait_policy 透传")


# ============================================================
# 4. 缓存红线（装配期 system 字节一致）
# ============================================================

def test_system_byte_stable():
    """同配置两次装配 system 字节一致（前缀缓存命中前提）。"""
    work = tempfile.mkdtemp(prefix="asm_")
    try:
        cfg = make_config(work)
        r1 = assemble_session(cfg)
        cfg2 = make_config(work)
        r2 = assemble_session(cfg2)
        assert r1.session.system_message == r2.session.system_message, \
            "同配置 system 应字节一致"
        assert len(r1.session.system_message) > 0
        # tools_description 单源
        assert "tools-desc" in r1.session.system_message
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 缓存红线（同配置装配 system 字节一致）")


# ============================================================
# 5. MCP command 类型校验（2026-08-14 P3 边角）
# ============================================================

def test_mcp_command_validation():
    """MCP command 字符串/空数组/空元素 → 启动前校验 + 明确错误（不崩不启动）。

    背景：toml 里 command = "npx -y ..."（字符串）时 MCP 层按
    command[0]/command[1:] 逐字符拆分——启动失败信息极其误导。
    修复：装配期校验——非法形式写入 mcp_results 明确错误，不触达
    MCP 层；合法数组形式照常尝试启动。
    """
    from deeparche.builtin.mcp import MCPManager
    from deeparche.orch.bootstrap import build_agent

    work = tempfile.mkdtemp(prefix="asm_")
    try:
        components = build_agent(
            api_key="sk-test", base_url="https://a/v1",
            model="mimo-v2.5-pro", work_dir=work,
            # 2026-08-24（MCP 独立化）：经工厂回调创建（orch 零依赖 builtin）
            mcp_manager_factory=lambda reg: MCPManager(registry=reg),
            mcp_servers=[
                {"name": "bad-str", "command": "npx -y server"},
                {"name": "bad-empty", "command": []},
                {"name": "bad-items", "command": ["ok", ""]},
            ])
        results = components.mcp_results
        assert {n for n, _, _ in results} == {"bad-str", "bad-empty", "bad-items"}, \
            f"三个非法配置都应登记: {results}"
        for name, ok, err in results:
            assert ok is False, f"{name} 不应启动"
            assert "字符串数组" in err, f"{name} 错误应说明数组形式: {err}"
        assert components.mcp_manager is not None, "装配不被阻断"

        # 合法数组形式：不落校验文案（立即退出进程 → 连接失败——错误
        # 来自 MCP 层而非校验层）
        components2 = build_agent(
            api_key="sk-test", base_url="https://a/v1",
            model="mimo-v2.5-pro", work_dir=work,
            mcp_manager_factory=lambda reg: MCPManager(registry=reg),
            mcp_servers=[{"name": "legal",
                          "command": [sys.executable, "-c", "import sys; sys.exit(1)"],
                          "timeout": 5}])
        assert components2.mcp_results, "合法形式应尝试启动并登记结果"
        assert "字符串数组" not in components2.mcp_results[0][2], \
            f"合法形式不应被校验拒绝: {components2.mcp_results[0]}"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ MCP command 校验（字符串/空数组/空元素明确报错 + 合法形式放行）")


def test_user_tools_registration():
    """用户工具装配（2026-08-18——[tools] paths 通道）：tool_registrars
    在 build_agent 第 1 步执行——工具注册 + user_tools 反馈 + 空注册 warn
    + 执行失败包装 ValueError。"""
    from deeparche.orch.bootstrap import build_agent

    def registrar(registry, *, work_dir, tools_config=None):
        registry.add(name="ut_probe", description="用户探针",
                     fn=lambda: "ut-ok", read_only=True)

    def registrar_empty(registry, *, work_dir, tools_config=None):
        pass  # 空注册——warn

    def registrar_boom(registry, *, work_dir, tools_config=None):
        raise RuntimeError("boom")

    # ① 正常注册：user_tools 反馈 + 工具可用
    # 2026-08-19（污染修复）：build_agent 补 work_dir=临时目录——此前缺省
    # 用 cwd（全量测试在 code\deeparche 跑——在代码目录建 .deeparche）
    work = tempfile.mkdtemp(prefix="asm_")
    comps = build_agent(
        api_key="k", base_url="https://x", model="m",
        work_dir=work,
        register_tools=lambda registry: None,
        tool_registrars=[registrar],
    )
    assert "ut_probe" in comps.tools.names
    assert comps.user_tools == ["ut_probe"], comps.user_tools
    assert comps.tools.execute("ut_probe", {}) == "ut-ok"

    # ② 空注册：warn（stderr）+ user_tools 空——不阻断
    import contextlib
    import io
    buf = io.StringIO()
    with contextlib.redirect_stderr(buf):
        comps2 = build_agent(
            api_key="k", base_url="https://x", model="m",
            work_dir=work,
            register_tools=lambda registry: None,
            tool_registrars=[registrar_empty],
        )
    assert "未注册任何工具" in buf.getvalue()
    assert comps2.user_tools == []

    # ③ 执行失败：包装 ValueError（显式报错——代码资产静默失效最坏）
    try:
        build_agent(
            api_key="k", base_url="https://x", model="m",
            work_dir=work,
            register_tools=lambda registry: None,
            tool_registrars=[registrar_boom],
        )
        assert False, "应抛 ValueError"
    except ValueError as exc:
        assert "执行失败" in str(exc) and "boom" in str(exc), str(exc)

    # ④ None（默认）零行为
    comps4 = build_agent(
        api_key="k", base_url="https://x", model="m",
        work_dir=work,
        register_tools=lambda registry: None,
    )
    assert comps4.user_tools == []
    print("✅ 用户工具装配（注册/反馈/空注册 warn/失败包装/默认零行为）")


# ============================================================
# 运行
# ============================================================

def test_preset_runtime_setters():
    """预设切换运行期 setter：`[prompts]` 整表（loop 反馈）+
    `[model_calls]` section 级 effective（通道 C 服务 override）——零缓存影响。"""
    from deeparche.orch.bootstrap import build_agent
    from deeparche.product.orch.agents import AgentPreset, apply_preset
    from deeparche.product.orch.model_calls import SystemModelCallService

    work = tempfile.mkdtemp(prefix="asm_")
    comps = build_agent(
        api_key="k", base_url="https://x", model="m",
        work_dir=work,  # 2026-08-19：临时目录防污染
        register_tools=lambda registry: None,
    )
    comps.model_calls = SystemModelCallService(work)
    loop = comps.loop
    context = comps.context
    session = comps.session
    # 构造带 [prompts] 整表 / [model_calls] section 覆盖的预设
    preset = AgentPreset(
        name="custom", description="自定义",
        prompts={"loop_messages": {
            "max_turns_warning": "自定义警告 {max_turns}"}},
        model_calls={"summarize": {"prompt_user": "自定义摘要提示词"}},
    )
    apply_preset(loop, context, session, comps, comps.tools,
                 preset, "倾向文本",
                 work_dir=scratch_path("asm_preset_wd_"))
    # ① loop 反馈消息更新（事件流文本——不进 system/context）
    assert loop._messages["max_turns_warning"] == "自定义警告 {max_turns}"
    # ② 摘要模板经通道 C 服务 override（单一真源）
    assert comps.model_calls.call_config("summarize")["prompt_user"] \
        == "自定义摘要提示词"
    # ③ 0.46：身份固定写入 system（不再有 user 锚点路径）
    assert "倾向文本" in session.system_message, "agent 身份必须进 system"
    # ④ 未提供 [prompts]/[model_calls] → 全局/内置默认（不保留上个 agent）
    from deeparche.core.loop import DEFAULT_LOOP_MESSAGES
    preset2 = AgentPreset(name="none", description="无覆盖")
    apply_preset(loop, context, session, comps, comps.tools, preset2, "",
                 work_dir=scratch_path("asm_preset_wd_"))
    assert loop._messages["max_turns_warning"] == \
        DEFAULT_LOOP_MESSAGES["max_turns_warning"], "无提供 → 内置默认"
    assert comps.model_calls._config_override == {}, \
        "无提供 → effective 为空全局基线（不保留上个 agent；不按 section 读盘）"
    print("✅ 预设运行期 setter（[prompts] 整表 / [model_calls] section——零缓存影响）")


def test_llm_injection():
    """A′3（2026-09-12）：BuildConfig.llm 一级注入——跳过 adapter 构建且可用。"""
    from deeparche.core.types import StreamEvent
    from deeparche.orch.bootstrap import BuildConfig, build_agent

    class MockLLM:
        adapter = None  # 无 adapter 的注入对象（回退属性路径）

        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="hi")
            yield StreamEvent(type="done")

        def complete(self, *a, **k):
            return ("hi", None, None, None, None)

    work = tempfile.mkdtemp(prefix="dach_llm_inject_")
    mock = MockLLM()
    comp = build_agent(BuildConfig(work_dir=work, api_key="", llm=mock))
    assert comp.llm is mock, "注入的 llm 应原样进入 components"
    assert comp.adapter is None, "无 adapter 属性应回退 None"
    events = list(comp.loop.run_stream("hi"))
    assert any(e.type == "done" for e in events), "注入后 loop 应可运行（不触网）"
    print("✅ LLM 一级注入（跳过 adapter 构建 + loop 可用）")


def test_session_priority_behavior():
    """行为验证（2026-09-13 重设计）：显式 > 智能体预设 > toml > 域默认。"""
    preset_30 = type("P30", (), {
        "name": "p30", "description": "", "mode": "all",
        "system_prompt": "", "tool_policy": None,
        "max_turns": 30,
        "default_level": None,
    })()

    def _assemble(toml_max=None, preset=None, overrides=None):
        work = tempfile.mkdtemp(prefix="asm_prio_")
        cfg = make_config(work)
        if toml_max is not None:
            cfg.toml_config = {**cfg.toml_config, "agent": {"max_turns": toml_max}}
        if preset is not None:
            cfg.start_preset = preset
        cfg.overrides = overrides  # 显式设定（None = 无显式覆盖——清除 make_config 基线）
        return assemble_session(cfg)

    # 1) 域默认（无 toml/预设/显式）
    assert _assemble().loop.max_turns == 0, "域默认 0（不限制）"
    # 2) toml 覆盖域默认
    assert _assemble(toml_max=7).loop.max_turns == 7
    # 3) 智能体预设 > toml
    assert _assemble(toml_max=7, preset=preset_30).loop.max_turns == 30
    # 4) 显式 > 智能体预设 > toml
    assert _assemble(toml_max=7, preset=preset_30,
                     overrides=_SessionOverrides(max_turns=5)).loop.max_turns == 5
    # 5) 显式 0（不限制）有效
    assert _assemble(toml_max=7,
                     overrides=_SessionOverrides(max_turns=0)).loop.max_turns == 0
    print("✅ 会话配置优先级行为（显式 > 智能体预设 > toml > 域默认）")


def test_provider_connection_keys_passthrough():
    """R1 尾巴 2026-09-16：[providers.<id>].timeout/max_retries → 装配映射。

    验证清单 P1 项：配置键经唯一装配点（assemble_session）进入 BuildConfig
    → build_llm_client（llm.read_timeout/max_retries 与 adapter 同步）；
    未配置 = llm.constants（不配不改行为）。
    """
    from deeparche.orch.providers import ProviderSpec

    work = tempfile.mkdtemp(prefix="asm_conn_")
    try:
        # ① 显式配置：45s / 2 次
        cfg = make_config(work)
        cfg.toml_config = {**cfg.toml_config, "providers": {"mock": {
            "base_url": "https://x", "api_key": "${MOCK_KEY}",
            "timeout": 45, "max_retries": 2}}}
        cfg.active_spec = ProviderSpec(
            id="mock", name="mock", base_url="https://x",
            api_key="${MOCK_KEY}", protocol="compatible",
            timeout=45.0, max_retries=2)
        r = assemble_session(cfg)
        assert r.components.llm.read_timeout == 45, r.components.llm.read_timeout
        assert r.components.llm.max_retries == 2, r.components.llm.max_retries
        assert r.components.llm.adapter.timeout == 45.0
        assert r.components.llm.adapter.max_retries == 2

        # ② 缺省：未配 → llm.constants（逐字节等价旧行为）
        cfg2 = make_config(work)
        cfg2.active_spec = ProviderSpec(
            id="mock", name="mock", base_url="https://x",
            api_key="${MOCK_KEY}", protocol="compatible")
        r2 = assemble_session(cfg2)
        assert r2.components.llm.read_timeout == int(_DEFAULT_TIMEOUT_S)
        assert r2.components.llm.max_retries == _DEFAULT_MAX_RETRIES
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 供应商连接键映射（timeout/max_retries → llm 单点；缺省=constants）")


def test_channel_c_model_calls_follow_live_model_ref():
    """AUX-1：assembly 的 title/summarize/reviewer fallback 跟随 live 模型锚。"""
    from types import SimpleNamespace as NS
    from deeparche.product.orch.model_state import write_command_state

    work = tempfile.mkdtemp(prefix="asm_aux1_")
    try:
        result = assemble_session(make_config(work))
        assert result.model_calls.fallback_id() == "mock"
        assert result.model_calls.fallback_model_id() == "mock-model"
        for name in ("title", "summarize", "reviewer"):
            assert result.model_calls.effective_provider(name) == "mock", name

        st = NS(provider="switched", model="switched-model",
                spec=NS(id="switched", base_url="https://switched.invalid/v1",
                        protocol="compatible", api_key="", models=None,
                        pricing="x", append_suffix=True, headers={},
                        timeout=_DEFAULT_TIMEOUT_S,
                        max_retries=_DEFAULT_MAX_RETRIES), thinking=False,
                effort="", max_output_tokens=None, context_window=None)
        ctx = NS(components=result.components, model="", thinking=False,
                 thinking_effort="", max_output_tokens=None,
                 context_window=None, active_spec=None, subagent_mgr=None,
                 session=NS())
        write_command_state(ctx, st, persist=False)

        assert result.components.model_ref["model"] == "switched-model"
        assert result.model_calls.fallback_id() == "switched"
        assert result.model_calls.fallback_model_id() == "switched-model"
        for name in ("title", "summarize", "reviewer"):
            assert result.model_calls.effective_provider(name) == "switched", name
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ assembly model_calls live provider/model 跟随当前会话")


def test_channel_c_model_calls_explicit_override_wins():
    """显式 [model_calls.title] provider 不被 live fallback 覆盖。"""
    import dataclasses
    from types import SimpleNamespace as NS

    work = tempfile.mkdtemp(prefix="asm_aux1_explicit_")
    try:
        cfg = make_config(work)
        write(work, ".deeparche/deeparche.toml",
              "[providers.mock]\n"
              'base_url = "https://x"\napi_key = "mock-key"\n'
              'protocol = "compatible"\ndefault_model = "mock-model"\n'
              "[model_calls.title]\n"
              'provider = "mock"\nmodel = "mock-model"\n')
        # P1：装配读取的是**已加载**的 toml_config（effective model_calls），
        # 不在运行期按缺失 section 回读磁盘——文件后写需同步进配置。
        from deeparche.product.orch.config import load_config
        _loaded = load_config(work)
        cfg = dataclasses.replace(
            cfg, toml_config={**cfg.toml_config,
                              "model_calls": _loaded.get("model_calls") or {}})
        result = assemble_session(cfg)
        assert result.model_calls.effective_provider("title") == "mock"
        result.components.model_ref["spec"] = NS(id="switched")
        result.components.model_ref["model"] = "switched-model"
        assert result.model_calls.effective_provider("title") == "mock", \
            "显式 provider 必须优先于 live fallback"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 显式 model_calls provider 优先于 live fallback")


def test_channel_c_summarizer_wiring():
    """S3 2026-09-24：产品装配注入通道 C 摘要器（单源 + 成本行同源）。

    - `components.compaction.summarizer` = SystemModelSummarizer（摘要只经
      `invoke("summarize")`——无第二套 LLM 摘要请求拼装）；
    - `AssemblyResult.model_calls` = 装配期服务单例（摘要器持有同一引用
      ——title/summarize 成本行同源）；
    - 未配 `[model_calls.summarize].provider` → **回退主会话供应商**
      （2026-09-30：机制由 override 白名单统一到服务层 `fallback_provider`，
      公共契约 `effective_provider()` 表达）；
    - 全局 `[prompts]` 未知键（如 summary_prompt）→ 装配期 fail-visible；
      智能体级摘要模板由 `[model_calls]` section 覆盖承载。
    """
    from deeparche.product.orch.model_calls import (
        SystemModelCallService,
        SystemModelSummarizer,
    )

    work = tempfile.mkdtemp(prefix="asm_s3_")
    try:
        cfg = make_config(work)
        result = assemble_session(cfg)
        assert isinstance(result.compaction.summarizer, SystemModelSummarizer), \
            type(result.compaction.summarizer).__name__
        assert isinstance(result.model_calls, SystemModelCallService)
        assert result.model_calls is result.compaction.summarizer.service, \
            "摘要器与展示面共享同一服务实例（成本行同源）"
        # 主供应商回退（mock 未配 [model_calls.summarize].provider）
        assert result.model_calls.effective_provider("summarize") == "mock", \
            result.model_calls.effective_provider("summarize")
        # 0.43：产品默认 summarize Spec **有意复用** core 标签契约；
        # PLAN-000428 C1：隔离式 + text 输出（无主会话前缀/无 JSON 契约）。
        # PLAN-000479 WP3：协议在固定 system；prompt 只是 user 数据模板。
        from deeparche.core.compaction import SUMMARY_SYSTEM_PROMPT
        spec = result.model_calls.spec("summarize")
        assert spec.output_mode == "text", spec.output_mode
        assert spec.session_prefixed is False, spec.session_prefixed
        assert SUMMARY_SYSTEM_PROMPT.strip() in spec.prompt_system, \
            "产品 summarize system 必须复用 core 标签契约"
        assert spec.prompt_system.strip(), "摘要内置 system 不得为空"
        assert "[GOAL]" in spec.prompt_system and \
            "[TODO]" in spec.prompt_system
        assert '{"summary"' not in spec.prompt_system, \
            "C1：摘要不再强制 JSON"
        assert "只输出 JSON" not in spec.prompt_system
        assert "{guidance}" in spec.prompt_user
        assert "{turns}" in spec.prompt_user
        assert SUMMARY_SYSTEM_PROMPT.strip() not in spec.prompt_user, \
            "摘要协议不得进入 user 模板"
        # 全局 [prompts] 未知键 → 装配期 fail-visible（不静默忽略）
        cfg2 = make_config(work)
        cfg2.prompts_cfg = {"summary_prompt": "未知全局键"}
        try:
            assemble_session(cfg2)
            assert False, "全局 [prompts] 未知键应 fail-visible"
        except ValueError as exc:
            assert "summary_prompt" in str(exc) and "未知键" in str(exc), exc
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 通道 C 摘要器装配接线（单源 + 服务单例 + 供应商回退 + 旧全局键拒绝）")


def test_a5_build_agent_rejects_unknown_override():
    """A5（2026-10-16）：`build_agent(**overrides)` 的未知参数**必须可见**。

    此前 `hasattr(cfg, k)` 为假时**静默丢弃** ⇒ `build_agent(context_win=100)`
    什么都不发生（拼错的配置**无声失效**），与"配置错误必须可见"纪律相反。
    """
    from deeparche.orch.bootstrap import build_agent

    try:
        build_agent(context_win=100)          # 拼错（应为 context_window）
    except ValueError as exc:
        msg = str(exc)
        assert "context_win" in msg, msg
        assert "context_window" in msg, f"应给出最近候选: {msg}"
        print("✅ A5 未知参数可见报错（含最近候选）")
        return
    raise AssertionError("未知参数必须 raise ValueError（此前静默丢弃）")


def test_d2_inject_messages_config_end_to_end():
    """D2（2026-10-16）：`[prompts].inject_messages` **配置 ⇒ 实际生效**（三层）。

    为什么必须有这一条（本卡的关键判据）：键集收编（消费点齐全、三处同源）**不等于**
    配置生效——只要装配层没把 `cfg.inject_messages` 传给某个构造点，用户配了就
    **静默不生效**（"键在、无人传值"）。本用例只经**配置面**
    （`AssemblyConfig.prompts_cfg`——与 CLI / 服务面同一条入口）注入，再验证三个
    **不同层**的**实际输出文本**（不是只看表存进去了）：

      ① `deny_user`       —— 主循环（`core.loop`，经 `build_loop` 传值）
      ② `background_done` —— 装配期后台容器（`core.background`）
      ③ `skills_updated`  —— 面侧回合边界刷新（`product.capabilities`；面从
                             `components.inject_messages` 取值后透传）

    "未配置 ⇒ 逐字节不变" 由各消费点自带的用例覆盖（test_agent_loop /
    test_compaction / test_capabilities / test_subagent / test_hot_reload）。
    """
    import dataclasses
    from types import SimpleNamespace

    from deeparche.core.types import StreamEvent

    over = {
        "deny_user": "D2-DENY[{name}]",
        "background_done": "D2-BG[{task_id}] {result}",
        "skills_updated": "D2-SK {summary}",
    }
    work = tempfile.mkdtemp(prefix="asm_im_")
    try:
        cfg = make_config(work)
        cfg.prompts_cfg = {"inject_messages": over}
        result = assemble_session(cfg)

        # ⓪ 装配结果暴露（面侧读取的唯一单源）+ 平台构造点拿到同一张表
        assert result.inject_messages == over, result.inject_messages
        assert result.components.inject_messages == over, \
            result.components.inject_messages
        assert result.loop._inject_messages == over, result.loop._inject_messages
        assert result.background_runner._inject_messages == over, \
            result.background_runner._inject_messages

        # ① 主循环：ask → 用户拒绝（真事件协议回传；文案来自配置）
        class OneCallLLM:
            def stream(self, messages, tools=None, capabilities=None):
                yield StreamEvent(type="tool_call", tool_call={
                    "id": "c1", "name": "d2_probe", "arguments": {}})
                yield StreamEvent(type="done")

        reg = result.loop.tools
        if not reg.has("d2_probe"):
            @reg.register(name="d2_probe", description="D2 探针",
                          parameters={"type": "object", "properties": {}})
            def d2_probe() -> str:
                return "should not run"

        result.loop.llm = OneCallLLM()          # 不触网
        result.loop.safety_checker = lambda name, resources: ("ask", "需审批")
        denied: list[str] = []
        for ev in result.loop.run_stream("go"):
            if ev.type == "confirm_request":
                result.loop.resolve_confirm("deny")
            elif ev.type == "tool_result":
                denied.append(ev.tool_result)
        assert denied and all(r == "D2-DENY[d2_probe]" for r in denied), denied

        # ② 后台容器：真提交 + 真收口（`wait_all` 返回未通知的终态文本）
        bg_id = result.background_runner.submit(lambda: "ok-result")
        texts = result.background_runner.wait_all()
        assert texts == [f"D2-BG[{bg_id}] ok-result"], texts

        # ③ 面侧（运行时回合边界——CLI/--task 经 Harness turn.stream 同源）
        from deeparche.product.orch.turn_boundary import flush_turn_boundary

        class FakeSkillMgr:
            """最小技能管理器替身（`take_pending` 产出一条变更 → 触发通知）。"""

            def take_pending(self):
                return [{"name": "probe", "action": "added"}]

            def snapshot(self):
                return {"probe": 1}

            def apply_snapshot(self, prev):
                return None

        components = dataclasses.replace(result.components,
                                        skill_manager=FakeSkillMgr())
        messages_log: list[dict] = []
        # 与 runtime `_queue_user_text` 的真实调用点同形（含注入表透传）
        lines = flush_turn_boundary(
            background_runner=result.background_runner,
            context=result.context, messages_log=messages_log,
            components=components, work_dir=work, subagent_mgr=None,
            inject_messages=getattr(components, "inject_messages", None))
        assert any("D2-SK +1（probe）" in text for _kind, text in lines), lines
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ D2 配置 ⇒ 三层实际生效（deny_user / background_done / skills_updated）")


def test_a2_max_parallel_tools_config_end_to_end():
    """A2⑥（2026-10-16）：`[agent] max_parallel_tools` **配置 ⇒ 实际生效**。

    判据（缺一即红）：
    ① 未配置 ⇒ 出厂默认 4（**逐字不变**——与单源常量同值）；
    ② 配了 7 ⇒ **真装配出来的** `loop.max_parallel_tools` = 7（只看 SessionConfig
       解析值只能证明"读到了键"，证明不了"传到了 loop"）；
    ③ 非法值（0/负数/字符串）⇒ **ValueError 可见报错**（不静默回退）；
    ④ 与单源常量一致（`core.tools.DEFAULT_MAX_PARALLEL_TOOLS`）。
    """
    from deeparche.core.tools import DEFAULT_MAX_PARALLEL_TOOLS

    work = tempfile.mkdtemp(prefix="asm_mpt_")
    try:
        # ① 未配置（夹具 toml 无 [agent].max_parallel_tools）
        cfg = make_config(work)
        result = assemble_session(cfg)
        assert result.loop.max_parallel_tools == DEFAULT_MAX_PARALLEL_TOOLS == 8, \
            result.loop.max_parallel_tools
        assert result.session_config.max_parallel_tools == 8, \
            result.session_config.max_parallel_tools

        # ② 配置 ⇒ 生效（与 CLI/服务面同一条配置入口——AssemblyConfig.toml_config）
        cfg2 = make_config(work)
        cfg2.toml_config = {**cfg2.toml_config, "agent": {"max_parallel_tools": 7}}
        result2 = assemble_session(cfg2)
        assert result2.loop.max_parallel_tools == 7, \
            f"配了不生效（静默死键）: {result2.loop.max_parallel_tools}"
        assert result2.session_config.max_parallel_tools == 7

        # ③ 非法值可见报错（0/负数 ⇒ 装配期 ValueError——不是 ThreadPool 时才炸）
        for bad in (0, -1, "many"):
            cfg3 = make_config(work)
            cfg3.toml_config = {**cfg3.toml_config,
                                "agent": {"max_parallel_tools": bad}}
            try:
                assemble_session(cfg3)
            except ValueError as exc:
                assert "max_parallel_tools" in str(exc), exc
            else:
                raise AssertionError(
                    f"[agent].max_parallel_tools = {bad!r} 应可见报错")
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ A2⑥ [agent] max_parallel_tools（默认不变 / 配置生效 / 非法可见报错）")


def test_cli_prompt_fields_are_derived_by_assembly():
    """OUT-000161：CLI 不传派生字段时，装配仍从 prompts/预设派生。

    identity 固定写入 system（旧 prompt_mode 设计不存在）
    fail-visible，不再有 user 分支）。
    """
    work = tempfile.mkdtemp(prefix="asm_derive_")
    try:
        cfg = make_config(work)
        cfg.tools_description_base = ""
        cfg.agent_prompt_text = ""
        cfg.framework_prompt = ""
        cfg.prompts_cfg = {
            "tools_description": "TOOLS-DERIVED",
            "framework_prompt": "FRAME-DERIVED",
        }
        result = assemble_session(cfg)
        assert "TOOLS-DERIVED" in result.tools_description, \
            result.tools_description
        assert result.agent_prompt_text == "FRAME-DERIVED", \
            result.agent_prompt_text
        assert "FRAME-DERIVED" in result.session.system_message

        # 预设 [prompts] 覆盖：必须压过全局 [prompts]，而不是只取全局
        cfg3 = make_config(work)
        cfg3.tools_description_base = ""
        cfg3.agent_prompt_text = ""
        cfg3.framework_prompt = ""
        cfg3.prompts_cfg = {
            "tools_description": "GLOBAL-TOOLS",
            "framework_prompt": "GLOBAL-FRAME",
        }
        cfg3.start_preset.prompts = {
            "tools_description": "PRESET-TOOLS",
            "framework_prompt": "PRESET-FRAME",
        }
        result3 = assemble_session(cfg3)
        assert "PRESET-TOOLS" in result3.tools_description, \
            result3.tools_description
        assert "GLOBAL-TOOLS" not in result3.tools_description
        assert result3.agent_prompt_text == "PRESET-FRAME", \
            result3.agent_prompt_text
        assert "PRESET-FRAME" in result3.session.system_message
        assert "GLOBAL-FRAME" not in result3.agent_prompt_text
        print("✅ CLI 派生字段（装配从 prompts/预设补齐；identity 固定 system）")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_package_policy_model_info_disabled_end_to_end():
    """disabled builtin:model_info 真实装配：不注册、catalog 状态 disabled。"""
    from functools import partial
    from deeparche.product.orch.app import register_subagent_tool
    from deeparche.product.tools.namespace import package_catalog_snapshot

    work = tempfile.mkdtemp(prefix="asm_pkg_policy_")
    try:
        cfg = make_config(work)
        cfg.tools_cfg["policy"] = {
            "exclude_packages": ["builtin:model_info"]}
        cfg.toml_config.setdefault("tools", {})["policy"] = {
            "exclude_packages": ["builtin:model_info"]}
        cfg.subagent_tool_register = partial(
            register_subagent_tool, providers={},
            toml_config=cfg.toml_config, cost_presets={})
        result = assemble_session(cfg)
        assert "model_info" not in result.master_tools.names, \
            result.master_tools.names
        assert "subagent" in result.master_tools.names, \
            result.master_tools.names
        entries = {e["package_ref"]: e for e in package_catalog_snapshot(
            result.master_tools)}
        assert entries["builtin:model_info"]["status"] == "disabled", entries
        assert entries["builtin:subagent"]["status"] == "enabled", entries
        # 0.50.0 Phase 3：消费面（scoped registry）同样按包拒绝；
        # master 只是定义池/诊断。
        assert result.tools is not result.master_tools
        assert "model_info" not in result.tools.names, result.tools.names
        assert "subagent" in result.tools.names, result.tools.names
        scoped_entries = {e["package_ref"]: e for e in package_catalog_snapshot(
            result.tools)}
        assert scoped_entries["builtin:model_info"]["status"] == "disabled"
        assert scoped_entries["builtin:subagent"]["status"] == "enabled"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ 装配端到端：builtin:model_info disabled 不注册，catalog 可查询")


if __name__ == "__main__":
    tests = [
        test_subagent_configs_merge,
        test_preset_passthrough,
        test_subagent_manager_and_callback,
        test_subagent_disabled_keeps_manager_and_tools,
        test_capabilities_and_wait_policy,
        test_system_byte_stable,
        test_mcp_command_validation,
        test_user_tools_registration,
        test_preset_runtime_setters,
        test_llm_injection,
        test_session_priority_behavior,
        test_provider_connection_keys_passthrough,
        test_channel_c_model_calls_follow_live_model_ref,
        test_channel_c_model_calls_explicit_override_wins,
        test_channel_c_summarizer_wiring,
        test_d2_inject_messages_config_end_to_end,
        test_a2_max_parallel_tools_config_end_to_end,
        test_cli_prompt_fields_are_derived_by_assembly,
        test_package_policy_model_info_disabled_end_to_end,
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
        print(f"\n装配层测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n装配层测试全部通过 ✅（{len(tests)} 项）")
    test_a5_build_agent_rejects_unknown_override()
