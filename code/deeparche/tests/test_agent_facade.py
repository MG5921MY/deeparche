#!/usr/bin/env python3
"""Agent 门面测试（2026-09-10 Phase 3——生产级同构调用层）。

覆盖：
- 真实装配链（load_config → load_providers → assemble_session）+ 假 adapter 注入
- run（同步回合）：审批默认拒绝路径仍完成回合并落盘
- 会话持久化（run 后 session 文件可 load）
- 公开面（deeparche.Agent 可导入且在 __all__）
"""

import contextlib
import os
import sys
import tempfile
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._config_fixture import write_config
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402
import deeparche.orch.providers as _providers_mod  # noqa: E402  # R1 打桩点（LLM 构造单源）

_TOML = """\
[approval]
tool_confirmation = true

# Wave2：门面测试不测 git 快照；关闭 baseline 子进程成本。
[snapshot]
enabled = false

[providers.fake]
name = "Fake"
base_url = "https://fake.local"
api_key = "${FAKE_KEY}"
protocol = "compatible"
models = ["fake-model"]
default_model = "fake-model"
"""


class FakeAdapter:
    """假协议适配器（chat_stream 归一化事件 dict——LLMClient 契约）。"""

    model = "fake-model"
    base_url = "https://fake.local/v1"
    api_key = "k"
    thinking = None
    timeout = 120.0
    max_retries = 3
    append_suffix = True
    headers: dict = {}
    prompt_cache = None
    _client = None  # LLMClient.__init__ 读取（SDK 懒建标记——假实现无 SDK）

    def __init__(self):
        self.calls = 0

    def chat_stream(self, messages, tools=None, capabilities=None, format=None,
                    **kwargs):
        self.calls += 1
        from deeparche.core.types import Usage
        if self.calls == 1:
            yield {"type": "tool_call_done", "tool_call": {
                "id": "tc1", "name": "shell_execute",
                "arguments": '{"command": "echo facade-test"}'}}
            yield {"type": "done",
                   "usage": Usage(input_tokens=5, output_tokens=1)}
        else:
            yield {"type": "text", "delta": "已处理完成。"}
            yield {"type": "done",
                   "usage": Usage(input_tokens=5, output_tokens=2)}


def _make_workdir() -> Path:
    work = Path(tempfile.mkdtemp(prefix="facade_"))
    write_config(work, "deeparche.toml", _TOML, encoding="utf-8")
    return work


@contextlib.contextmanager
def _isolated_user_config():
    """单源：`_test_bootstrap.scoped_user_config`（前缀仅诊断）。"""
    from deeparche.tests._test_bootstrap import scoped_user_config
    with scoped_user_config(prefix="facade_home_"):
        yield


def test_agent_run_deny_default():
    """无审批回调 → 默认拒绝；回合继续并落盘（安全默认）。"""
    import deeparche.orch.bootstrap as bs
    from deeparche import Agent

    work = _make_workdir()
    os.environ["FAKE_KEY"] = "k"
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **kw: FakeAdapter()
    try:
        with _isolated_user_config():
            agent = Agent(provider="fake", work_dir=str(work))
            out = agent.run("执行一个命令")
            assert "已处理完成" in out, out
            sid = agent.session_id
            loaded = agent.session_mgr.load_window(sid)
            assert loaded is not None, "运行后应落盘会话"
            from deeparche.product.orch.transcript_view import (
                messages_from_transcript)
            assert messages_from_transcript(loaded["transcript"]), \
                "会话应包含消息"
            # 用量记账（2026-09-10 用户评测修复）：fake 返回 usage → total 应 >0
            total = (agent.cost_tracker.to_dict().get("total") or {})
            assert total.get("input_tokens", 0) > 0, \
                f"门面应把 done.usage 记账: {agent.cost_tracker.to_dict()}"
            agent.close()
        print("✅ Agent.run（默认拒绝路径）——回合完成 + 会话落盘")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_agent_resume_restores_history():
    """门面续接：新进程/新实例以 session_id 构造 → 历史消息恢复。"""
    import deeparche.orch.bootstrap as bs
    from deeparche import Agent

    work = _make_workdir()
    os.environ["FAKE_KEY"] = "k"
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **kw: FakeAdapter()
    try:
        with _isolated_user_config():
            agent = Agent(provider="fake", work_dir=str(work))
            agent.run("执行一个命令")
            sid = agent.session_id
            agent.close()
            # 新实例续接（同 work_dir + session_id）
            agent2 = Agent(provider="fake", work_dir=str(work), session_id=sid)
            assert agent2.session_id == sid
            assert len(agent2.messages_log) >= 2, (
                f"续接应恢复历史消息，实际 {len(agent2.messages_log)} 条")
            # 历史内容可检索（含首轮用户输入）
            assert any("执行一个命令" in str(m.get("content", ""))
                       for m in agent2.messages_log), agent2.messages_log
            agent2.close()
        print("✅ Agent 续接（session_id → 历史恢复）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


def test_agent_public_surface():
    """公开面：deeparche.Agent 可导入且在 __all__。"""
    import deeparche
    assert "Agent" in deeparche.__all__
    assert callable(deeparche.Agent)
    print("✅ 公开面：deeparche.Agent（__all__ 可解析）")


def test_facade_tools_paths_wiring():
    """A′5（2026-09-12）：门面接线 [tools] paths（此前仅 CLI/预设接线）。"""
    work = _make_workdir()
    tool_dir = work / "tools" / "echo_tool"
    tool_dir.mkdir(parents=True)
    (tool_dir / "tool.toml").write_text(
        '[tool]\nname = "facade_echo"\ntools = ["facade_echo"]\ncommands = []\nconfig_requires = []\ndescription = "回显"\n'
        'entry = "entry.py:register"\n', encoding="utf-8")
    (tool_dir / "entry.py").write_text(
        "def register(registry, *, work_dir, tools_config=None):\n"
        "    registry.add(name=\"facade_echo\", description=\"回显\",\n"
        "                 parameters={\"type\": \"object\", \"properties\": {}},\n"
        "                 fn=lambda: \"x\", read_only=True)\n", encoding="utf-8")
    write_config(work, "deeparche.toml",
        _TOML + '\n[tools]\npaths = ["tools/echo_tool/tool.toml"]\n',
        encoding="utf-8")
    with _isolated_user_config():
        os.environ["FAKE_KEY"] = "k"
        try:
            from deeparche import Agent
            a = Agent(provider="fake", api_key="k", work_dir=str(work))
            names = [t.name for t in a.components.tools.list_all()]
            a.close()
        finally:
            os.environ.pop("FAKE_KEY", None)
    assert "facade_echo" in names, f"[tools] paths 未接线: {names}"
    print("✅ 门面 [tools] paths 接线（注册面可见）")


def test_facade_session_dir_follows_work_dir():
    """A′5（2026-09-12）：会话目录随 work_dir（此前相对路径跟进程 cwd）。"""
    work = _make_workdir()
    other = Path(tempfile.mkdtemp(prefix="facade_cwd_"))
    old = os.getcwd()
    with _isolated_user_config():
        os.environ["FAKE_KEY"] = "k"
        try:
            os.chdir(other)
            from deeparche import Agent
            a = Agent(provider="fake", api_key="k", work_dir=str(work))
            # P4：未运行回合的会话不再落盘（退出兜底已删）——改为断言
            # 存储锚点随 work_dir（原意图：cwd 零污染）。
            sdir = Path(a.session_mgr.sessions_dir)
            assert str(sdir).startswith(str(work)), sdir
            a.close()
        finally:
            os.chdir(old)
            os.environ.pop("FAKE_KEY", None)
    stray = list((other / ".deeparche").glob("sessions/*/events.jsonl")) \
        if (other / ".deeparche").exists() else []
    assert not stray, f"cwd 不应被写入会话: {stray}"
    print("✅ 门面会话目录随 work_dir（cwd 零污染）")


def test_facade_loads_env_default():
    """A′5（2026-09-12）：门面默认加载 work_dir 的来源层 .env（与 CLI 同源）。"""
    work = _make_workdir()
    write_config(work, ".env", "FACADE_A5_TOKEN=secret-123\n", encoding="utf-8")
    os.environ.pop("FACADE_A5_TOKEN", None)
    try:
        with _isolated_user_config():
            from deeparche import Agent
            a = Agent(provider="fake", api_key="k", work_dir=str(work))
            a.close()
        assert os.environ.get("FACADE_A5_TOKEN") == "secret-123", \
            "默认应加载 .env（系统环境变量优先原则不变）"
        # load_env=False：不加载
        os.environ.pop("FACADE_A5_TOKEN", None)
        with _isolated_user_config():
            from deeparche import Agent
            a2 = Agent(provider="fake", api_key="k", work_dir=str(work),
                       load_env=False)
            a2.close()
        assert "FACADE_A5_TOKEN" not in os.environ, "load_env=False 不应加载"
        print("✅ 门面 .env 加载（默认开；load_env=False 关）")
    finally:
        os.environ.pop("FACADE_A5_TOKEN", None)


def test_agent_facade_sandbox_default_reads_config():
    """2026-09-14 修复：门面 sandbox_mode 默认 None → 读 [sandbox].mode。

    此前默认 "subprocess" 静默覆盖用户配置（如 [sandbox].mode="docker"
    被降级为 subprocess——安全面配置失效）。
    """
    import deeparche.orch.bootstrap as bs
    from deeparche import Agent

    work = _make_workdir()
    write_config(work, "deeparche.toml",
        _TOML + '\n[sandbox]\nmode = "passthrough"\n', encoding="utf-8")
    os.environ["FAKE_KEY"] = "k"
    orig = _providers_mod.build_adapter
    _providers_mod.build_adapter = lambda **kw: FakeAdapter()
    try:
        with _isolated_user_config():
            agent = Agent(provider="fake", work_dir=str(work))
            assert agent._runtime.sandbox_mode == "passthrough", \
                f"门面默认应读配置: {agent._runtime.sandbox_mode}"
            agent.close()
        print("✅ Agent 门面 sandbox 默认读配置（不再覆盖 [sandbox].mode）")
    finally:
        _providers_mod.build_adapter = orig
        os.environ.pop("FAKE_KEY", None)


if __name__ == "__main__":
    setup_stdout()
    for fn in (test_agent_run_deny_default, test_agent_resume_restores_history,
               test_facade_tools_paths_wiring,
               test_facade_session_dir_follows_work_dir,
               test_facade_loads_env_default,
               test_agent_public_surface,
               test_agent_facade_sandbox_default_reads_config):
        fn()
    print("门面测试全部通过 ✅")
