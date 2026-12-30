#!/usr/bin/env python3
"""
api 命令副作用测试（2026-08-06——第三轮行为验证固化：25 个未测含副作用命令）。

覆盖（非交互 + 错误参数安全性）：
- /agent-new：未注册（零兼容）；旧命令不产生写盘路径
- /checkpoint：真实 git 快照仓库提交（hash 有效）
- /sessions resume：重建（context.turns + 切换 session_id）/ 无 system_prompt 不崩溃
- /agent：system 重建 confirm 门控（拒绝不切换 / 同意切换 + 持久化）
- /provider /model：凭证缺失拒绝 / 未知供应商拒绝（非交互安全）
- /skills：show 子命令分发（list/search/count/changes/show）+ 未知子命令/缺参可见提示
  + **只打印不注入**（2026-10-17 子菜单补齐）

运行：python tests/test_commands_side_effects.py
"""

import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # 导入即钉扎临时根（.tmp/scratch/）

from deeparche.product.api.commands import CommandContext, register_commands
from deeparche.core.context import ContextManager
from deeparche.core.loop import AgentLoop
from deeparche.core.types import Turn
from deeparche.core.tools import ToolRegistry


class FakeLLM:
    def stream(self, messages, tools=None, capabilities=None):
        from deeparche.core.types import StreamEvent
        yield StreamEvent(type="text", delta="ok")
        yield StreamEvent(type="done", content="ok")


class FakeSession:
    def __init__(self, checkpoint=None):
        self.checkpoint = checkpoint or {"revert_stack": [], "name": None,
                                         "points": [], "turns": []}
        self.system_message = "sys-msg"

    def update_system_message(self, msg):
        self.system_message = msg


class FakeMgr:
    """事件感知 fake（P4 复核选项 A）：save_index 记录 + 真实 FileSessionStore。

    不再提供 save（平台无兜底）；`sessions` 注入仍用于 /sessions resume 等夹具。
    """

    def __init__(self, sessions=None, store=None):
        import tempfile as _tf
        from pathlib import Path as _P
        from deeparche.orch.session import FileSessionStore
        self.sessions = sessions or {}
        self._store = store if store is not None else FileSessionStore(
            sessions_dir=_P(_tf.mkdtemp(prefix="fake_mgr_")) / "sessions")
        self.sessions_dir = self._store.sessions_dir
        self.saved = []

    def save_index(self, sid, **kw):
        self.saved.append((sid, [], kw))
        from deeparche.tests.support.context_fixture import prompt_spec_dict
        kw.setdefault("system_spec",
                      prompt_spec_dict(str(kw.get("system_prompt") or "")))
        return self._store.save_index(sid, **kw)

    def open_journal(self, sid, *, read_only=False, lease=None):
        """存储端口（Phase 0.5）：包装层同样经真实 File 后端开 journal。"""
        return self._store.open_journal(
            sid, read_only=read_only, lease=lease)

    def load_detail(self, sid):
        return self._store.load_detail(sid)

    def load_window(self, sid):
        if sid in self.sessions:
            return self.sessions[sid]
        return self._store.load_window(sid)

    def load_window_at(self, sid, target_seq):
        return self._store.load_window_at(sid, target_seq)

    def recover_window(self, sid):
        if sid in self.sessions:
            return self.sessions[sid]
        return self._store.recover_window(sid)

    def update_checkpoint(self, sid, checkpoint):
        return self._store.update_checkpoint(sid, checkpoint)

    def list_sessions(self):
        return self._store.list_sessions()

    def set_name(self, sid, name):
        return self._store.set_name(sid, name)

    def reserve_sid(self, sid):
        return self._store.reserve_sid(sid)

    def clone_session_storage(self, source_id, target_id, *, through_seq=None):
        return self._store.clone_session_storage(
            source_id, target_id, through_seq=through_seq)

    def finalize_cloned_session(self, staging_id, target_id):
        return self._store.finalize_cloned_session(staging_id, target_id)

    def read_staged_snapshot(self, staging_id, *, source_id):
        return self._store.read_staged_snapshot(
            staging_id, source_id=source_id)

    def rewrite_staged_session(self, staging_id, *, target_id, snapshot,
                               event_transform=None, append_events=()):
        return self._store.rewrite_staged_session(
            staging_id, target_id=target_id, snapshot=snapshot,
            event_transform=event_transform, append_events=append_events)

    def acquire_writer(self, sid, owner_id):
        return self._store.acquire_writer(sid, owner_id)

    def release_writer(self, sid, owner_id):
        return self._store.release_writer(sid, owner_id)

    def writer_lease(self, sid):
        return self._store.writer_lease(sid)

    def delete(self, sid):
        return self._store.delete(sid)

    def close(self):
        pass


class FakeCost:
    pricing = type("P", (), {"symbol": "¥"})()

    class _Total:
        total_tokens = 0

    total = _Total()

    def to_dict(self):
        return {}

    def format_summary(self, context_window=None, multimodal=False, last_call=None, last_single=None):
        return "0 in / 0 out"

    def from_dict(self, data, pricing=None):
        return FakeCost()

    def restore_from(self, data):
        return None  # 原地恢复（2026-09-13——保持实例身份；假体不记数据）


def make_ctx(work_dir: str, confirm_result: bool = False,
             with_snapshot: bool = False, store=None) -> CommandContext:
    """构造命令上下文（可配置 confirm 决策 + 快照仓库 + 会话存储后端）。"""
    loop = AgentLoop(FakeLLM(), ContextManager(system_message="s"),
                     ToolRegistry())
    # P4 复核：命令落盘走事件索引——上下文挂 journal（fake 无 sessions_dir 时跳过）
    _mgr = FakeMgr(store=store)
    _journal = _mgr.open_journal("s1")
    loop.context.attach_event_journal(_journal)
    loop.context.ensure_epoch("s", [])

    class FakeAdapter:
        model = "m"
        thinking = None

    class FakeLLMWithAdapter(FakeLLM):
        adapter = FakeAdapter()  # /config 用（llm.adapter.model）

    class FakeMgr2:
        def list_servers(self):
            return []

    class FakeSkillMgr:
        def list_skills(self):
            return []
        # 2026-08-24（工具化——注入移除）：inject_catalog/inject_skill 已
        # 删除——skill 工具族（list/search/get/count）经 builtin 注册——
        # /skills 命令只读 list_skills（引导化——不注入）

    checkpoint_repo = None
    if with_snapshot:
        from deeparche.product.orch.checkpoint import SnapshotRepo
        data_dir = os.path.join(tempfile.mkdtemp(prefix="snap_"), "snapshot")
        checkpoint_repo = SnapshotRepo(work_dir, data_dir=data_dir)

    class FakeComponents:
        """组件包替身——**必须与真实装配同形**（2026-10-20 装配链审计）：

        模型变更会把状态写到 H1–H3（`rebuild_llm` / `compaction.max_tokens`
        / `loop.capabilities`）——此前本替身缺 `loop` 与 `compaction`，
        等于"测试假装只有 adapter 一个持有者"，正是漏更新类的温床。
        """

        def __init__(self, loop):
            self.llm = FakeLLMWithAdapter()
            self.adapter = FakeAdapter()
            self.checkpoint = checkpoint_repo
            self.safety_policy = None
            self.compaction = type("C", (), {"max_tokens": 0})()
            self.mcp_manager = FakeMgr2()
            self.skill_manager = FakeSkillMgr()
            self.loop = loop

    ctx = CommandContext(
        loop=loop, context=loop.context,
        session=FakeSession(),
        components=FakeComponents(loop),
        master_tools=ToolRegistry(), tools=loop.tools,
        cost_tracker=FakeCost(), session_mgr=_mgr,
        writer_owner="test-root-owner",
        background_runner=None, subagent_mgr=None,
        # 2026-08-24（plan 智能体化）：测试环境提供 plan 预设（真实环境
        # 由内置 agents/plan 发现）
        agent_presets={"plan": type("P", (), {
            "name": "plan", "description": "计划", "system_prompt": "计划流程",
            "skills": [], "tools": [], "mcp": [],
            "path": None, "tool_policy": None,
            "default_level": None, "max_turns": None, "loop_messages": None,
            "summary_prompt": None, "model": None, "hooks": None,
            "mode": "all", "execution_mode": "auto", "persistent": False,
            "sampling": None})()},
        default_preset=type("P", (), {
            "name": "build", "description": "", "system_prompt": ""})(),
        start_preset=type("P", (), {
            "name": "build", "description": "", "system_prompt": ""})(),
        agent_prompt_text="",
        providers={}, active_spec=type("S", (), {
            "protocol": "compatible", "id": "d", "pricing": "x",
            "base_url": "https://x"})(),
        args=type("A", (), {"model": "m",
                            "provider": "d", "thinking": True,
                            "max_output_tokens": None,
                            "context_window": None})(),
        runtime=None, history=None,
        subagent_configs={}, subagent_policy={},
        prompts_cfg={}, toml_config={}, cost_presets=None,
        messages_log=[], current_session_id="s1",
        cost_display=False,
        thinking_effort="low",
        model="m", provider="d", thinking=True,
        max_output_tokens=None, context_window=None,
        media_exts=None,
        history_max=50, compact_soft=0.5, compact_hard=0.8,
        compact_force=0.9, compact_tail=16384, verbose=False,
        _confirm_impl=lambda prompt, command, args: confirm_result,
    )
    return ctx


# ============================================================
# 1. /agent-new（已删除——零兼容，不留旧写盘路径）
# ============================================================

def test_agent_new_removed_no_write_path():
    """0 兼容：/agent-new 未注册；旧命令不会创建 `.deeparche/agents`。"""
    work = tempfile.mkdtemp(prefix="agentnew_")
    try:
        reg = ToolRegistry()
        register_commands(reg)
        assert reg.find_command("/agent-new") is None
        assert "/agent-new" not in reg.command_names()
        assert not os.path.exists(
            os.path.join(work, ".deeparche", "agents")), \
            "旧命令不得再产生写盘路径"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ /agent-new（未注册；零兼容，无写盘路径）")


# ============================================================
# 2. /checkpoint（真实 git 快照提交）
# ============================================================

def test_checkpoint_real_git():
    """/checkpoint：真实 SnapshotRepo 提交——hash 有效 + 检查点记录。"""
    if shutil.which("git") is None:
        print("  [跳过] git 不可用")
        return
    work = tempfile.mkdtemp(prefix="cp_")
    with open(os.path.join(work, "a.py"), "w", encoding="utf-8") as f:
        f.write("v1")
    ctx = make_ctx(work, with_snapshot=True)
    feedback = []
    ctx.emit = lambda t, l="info": feedback.append(t)
    reg = ToolRegistry()
    register_commands(reg)
    reg.find_command("/checkpoint").handler(ctx, "test-cp")
    # 检查点已记录（session.checkpoint.points）
    points = ctx.session.checkpoint.get("points", [])
    assert len(points) == 1 and points[0]["label"] == "test-cp", points
    assert len(points[0]["hash"]) >= 7, "hash 应有效"
    assert any("检查点已记录" in f for f in feedback), feedback
    # /checkpoints 列表
    feedback.clear()
    reg.find_command("/checkpoints").handler(ctx, "")
    assert any("test-cp" in f for f in feedback), feedback
    shutil.rmtree(work, ignore_errors=True)
    print("✅ /checkpoint（真实 git 提交 + 记录 + 列表）")


# ============================================================
# 3. /sessions resume（重建 + 无 system_prompt 不崩溃）
# ============================================================

def test_resume_rebuild():
    """/sessions resume：重建 context.turns + 切换 session_id；无 system_prompt 不崩溃。"""
    work = tempfile.mkdtemp(prefix="resume_")
    old = os.getcwd()
    os.chdir(work)
    try:
        # ① 正常会话恢复（system + 历史）
        ctx = make_ctx(work)
        _hist = [{"role": "user", "content": "hi"},
                 {"role": "assistant", "content": "hello"}]
        from deeparche.tests.support.context_fixture import (
            context_from_messages, prompt_spec_dict)
        _hc = context_from_messages("sys-msg", _hist)
        ctx.session_mgr = FakeMgr(sessions={
            "old1": {
                "system_prompt": "sys-msg",
                "system_spec": prompt_spec_dict("sys-msg"),
                "messages": _hist,
                "cost_data": {},
                "events": [e.to_dict() for e in _hc.events],
                "checkpoint": {"revert_stack": [], "name": None},
            },
        })
        feedback = []
        ctx.emit = lambda t, l="info": feedback.append(t)
        import gc
        import weakref
        old_loop = ctx.loop
        old_context = ctx.context
        ctx.hot_reload_ref = {
            "loop": old_loop, "components": ctx.components,
            "master_tools": ctx.master_tools}
        old_policy = old_loop.compaction
        old_policy_ref = (weakref.ref(old_policy)
                          if old_policy is not None else None)
        old_context_ref = weakref.ref(old_context)
        reg = ToolRegistry()
        register_commands(reg)
        reg.find_command("/sessions").handler(ctx, "resume main old1")
        assert ctx.current_session_id == "old1"
        assert len(ctx.context.turns) == 2, "历史应重建为 turns"
        assert any("恢复会话" in f for f in feedback)
        assert ctx.components.compaction is ctx.loop.compaction, \
            "/sessions resume 后 components.compaction 必须跟随新 loop"
        assert ctx.components.loop is ctx.loop
        assert ctx.hot_reload_ref["loop"] is ctx.loop
        assert ctx.hot_reload_ref["loop"] is not old_loop
        del old_loop, old_context, old_policy
        gc.collect()
        if old_policy_ref is not None:
            assert old_policy_ref() is None, \
                "旧 policy 不应被产品 components 持有"
        assert old_context_ref() is None, "旧 context 不应被新 session 持有"
        # ② 无 system_prompt（旧会话/损坏）→ 不崩溃（第三轮修复）
        ctx2 = make_ctx(work)
        ctx2.session_mgr = FakeMgr(sessions={
            "broken": {"messages": [], "cost_data": {}, "checkpoint": {}},
        })
        feedback2 = []
        ctx2.emit = lambda t, l="info": feedback2.append(t)
        reg2 = ToolRegistry()
        register_commands(reg2)
        try:
            reg2.find_command("/sessions").handler(
                ctx2, "resume main broken")
            assert True, "无 system_prompt 不崩溃"
        except Exception as exc:
            assert False, f"无 system_prompt 崩溃: {exc}"
    finally:
        os.chdir(old)
        shutil.rmtree(work, ignore_errors=True)
    print("✅ /sessions resume（重建 turns + 切换 + 无 system 不崩溃）")


# ============================================================
# 4. /agent（system 重建 confirm 门控）
# ============================================================

def test_agent_switch_gated():
    """/agent：system 重建 confirm 拒绝不切换（非交互安全）；同意切换。"""
    work = tempfile.mkdtemp(prefix="agent_")
    old = os.getcwd()
    os.chdir(work)
    try:
        # 构造一个预设（锚定目录 .deeparche/agents/research——2026-08-16
        # 发现机制明确化：cwd/agents 裸目录默认不扫）
        os.makedirs(os.path.join(work, ".deeparche", "agents", "research"),
                    exist_ok=True)
        with open(os.path.join(work, ".deeparche", "agents", "research",
                               "agent.toml"), "w", encoding="utf-8") as f:
            f.write('[agent]\nname = "research"\ndescription = "检索"\n'
                    'mode = "all"\n')
        from deeparche.product.orch.agents import discover_presets
        # 有历史 + system 模式 → confirm 门控（拒绝不切换）
        ctx = make_ctx(work, confirm_result=False)
        ctx.agent_presets = discover_presets(work)
        ctx.context.reset_with_turns([Turn(role="user", parts=[])])
        feedback = []
        ctx.emit = lambda t, l="info": feedback.append(t)
        reg = ToolRegistry()
        register_commands(reg)
        reg.find_command("/agent").handler(ctx, "research")
        assert ctx.start_preset.name == "build", "拒绝不应切换"
        # 同意 → 切换
        ctx2 = make_ctx(work, confirm_result=True)
        ctx2.agent_presets = discover_presets(work)
        ctx2.context.reset_with_turns([Turn(role="user", parts=[])])
        feedback2 = []
        ctx2.emit = lambda t, l="info": feedback2.append(t)
        reg2 = ToolRegistry()
        register_commands(reg2)
        reg2.find_command("/agent").handler(ctx2, "research")
        assert ctx2.start_preset.name == "research", "同意应切换"
        assert any("agent: research" in f for f in feedback2), feedback2
    finally:
        os.chdir(old)
        shutil.rmtree(work, ignore_errors=True)
    print("✅ /agent（confirm 门控——拒绝不切换 / 同意切换）")


def _write_agent(work: str, name: str, text: str = "测试智能体") -> Path:
    d = Path(work) / ".deeparche" / "agents" / name
    d.mkdir(parents=True, exist_ok=True)
    (d / "agent.toml").write_text(
        f'[agent]\nname = "{name}"\ndescription = "{text}"\nmode = "all"\n',
        encoding="utf-8")
    return d


def test_agent_catalog_command_boundary():
    """OUT-000369：/agent 有参/无参都在命令边界刷新 catalog。

    启动 catalog 不含后加的 free；`/agent free` 必须刷新后发现并切换。
    无参菜单同样刷新（新增/删除/改名与菜单一致）。
    always-on 热重载不阻断显式 /agent（命令边界不是后台热重载）。
    """
    from deeparche.product.orch.agents import AgentCatalog

    work = tempfile.mkdtemp(prefix="agent_catalog_")
    old = os.getcwd()
    os.chdir(work)
    try:
        catalog = AgentCatalog.discover(work)
        assert catalog.resolve("free") is None, "初始快照不应有 free"
        ctx = make_ctx(work, confirm_result=True)
        ctx.agent_presets = catalog
        ctx.toml_config = {"tools": {}}
        ctx.start_preset = ctx.default_preset
        ctx.emit = lambda t, l="info": None

        free_dir = _write_agent(work, "free", "自由智能体")
        tdir = free_dir / "tools" / "probe_pkg"
        tdir.mkdir(parents=True)
        (tdir / "tool.toml").write_text(
            '[tool]\nname = "probe_pkg"\ntools = ["probe_tool"]\n'
            'entry = "entry.py:register"\ncommands = []\n',
            encoding="utf-8")
        (tdir / "entry.py").write_text(
            "def register(registry, *, work_dir, tools_config=None):\n"
            "    registry.add(name='probe_tool', description='probe',\n"
            "                 parameters={'type': 'object', 'properties': {}},\n"
            "                 fn=lambda: 'ok', read_only=True)\n",
            encoding="utf-8")
        (free_dir / "agent.toml").write_text(
            '[agent]\nname = "free"\ndescription = "自由智能体"\n'
            'mode = "all"\n'
            '[tools]\npaths = ["tools/probe_pkg/tool.toml"]\n',
            encoding="utf-8")

        reg = ToolRegistry()
        register_commands(reg)
        reg.find_command("/agent").handler(ctx, "free")
        assert ctx.start_preset.name == "free", "有参 /agent 应刷新后发现 free"
        assert catalog.resolve("free") is not None, "同一 catalog 必须含 free"
        assert "probe_tool" in ctx.tools.names, \
            f"/agent 必须完整加载目标 tools（always-on）: {ctx.tools.names}"

        # B3：同名显式 /agent 也必须完整 apply，不得 early return。
        (free_dir / "agent.toml").write_text(
            '[agent]\nname = "free"\ndescription = "自由智能体"\n'
            'mode = "all"\n', encoding="utf-8")
        reg.find_command("/agent").handler(ctx, "free")
        assert ctx.start_preset.name == "free"
        assert "probe_tool" not in ctx.tools.names, \
            f"同名 /agent 应卸载已删除 tools: {ctx.tools.names}"

        # no-arg：新增 menu 后菜单必须出现；选择后切换。
        _write_agent(work, "menu", "菜单智能体")
        seen: list[str] = []

        def _select(title, options):
            seen.extend(row[0] for row in options)
            return "menu"

        ctx.select = _select
        reg.find_command("/agent").handler(ctx, "")
        assert "free" in seen and "menu" in seen, seen
        assert ctx.start_preset.name == "menu", "无参菜单切换应使用刷新后的快照"

        # 删除 menu → 有参 /agent menu 必须在刷新后可见拒绝，不切换。
        shutil.rmtree(Path(work) / ".deeparche" / "agents" / "menu")
        before = ctx.start_preset.name
        feedback = []
        ctx.emit = lambda t, l="info": feedback.append(t)
        reg.find_command("/agent").handler(ctx, "menu")
        assert ctx.start_preset.name == before, "删除后不得切换到不存在预设"
        assert any("未找到预设" in t for t in feedback), feedback

        # DEC-000107 D2：未命中列表 == agent_options 名字序（不合成 code）；
        # /agent code 仍可切换（code 来自 catalog 真实位置）。
        from deeparche.product.orch.agents import agent_options
        expected = [n for n, _ in agent_options(catalog)]
        feedback.clear()
        reg.find_command("/agent").handler(ctx, "no-such-agent")
        assert any(f"可用: {', '.join(expected)}" in t for t in feedback), \
            (feedback, expected)
        assert "code" in expected, f"内置 code 应在 catalog: {expected}"
        assert ctx.start_preset.name == before, "未命中不得切换"
        reg.find_command("/agent").handler(ctx, "code")
        assert ctx.start_preset.name == "code", "/agent code 仍可切换"
    finally:
        os.chdir(old)
        shutil.rmtree(work, ignore_errors=True)
    print("✅ /agent 有参/无参刷新 catalog（新增/菜单/删除一致；always-on 不阻断）")


# ============================================================
# 5. /plan request_run（2026-08-15 真实终端验证修复）
# ============================================================



def test_diff_uses_snapshot_repo():
    """/diff 走独立快照仓库（2026-08-16 快照一致性修复——混淆残留清理）。

    背景：此前 /diff 直接 `git diff`（cwd）——①要求用户项目是 git
    仓库（违反"用户项目无需 git"承诺）②展示用户自己的未提交变更。
    修复：SnapshotRepo 基线 → 当前工作树——本测试的工作目录**无
    .git**（证明零用户 git 依赖）。
    """
    work = tempfile.mkdtemp(prefix="diff_snap_")
    with open(os.path.join(work, "a.txt"), "w", encoding="utf-8") as f:
        f.write("v1\n")

    ctx = make_ctx(work, with_snapshot=True)
    repo = ctx.components.checkpoint
    baseline = repo.baseline()
    assert baseline, "基线快照应成功（快照仓库自带 git——无需用户 .git）"
    ctx.session.checkpoint["baseline"] = baseline

    with open(os.path.join(work, "a.txt"), "w", encoding="utf-8") as f:
        f.write("v2\n")

    feedback = []
    ctx.emit = lambda t, l="info": feedback.append(t)
    reg = ToolRegistry()
    register_commands(reg)
    reg.find_command("/diff").handler(ctx, "")
    joined = "\n".join(feedback)
    assert "a.txt" in joined, f"应列出变更文件: {joined}"
    assert "+v2" in joined, f"diff 文本应含变更内容: {joined}"
    assert not os.path.exists(os.path.join(work, ".git")), \
        "工作目录不应依赖用户 .git"
    print("✅ /diff 走独立快照仓库（无用户 .git 依赖 + 基线→工作树 diff）")


def test_prompt_coverage_level_reversed():
    """覆盖级别反转（2026-08-16 裁决 ⚖️1）：智能体 > [prompts] > 默认。

    背景：此前 [prompts].framework_prompt 最高——用户选了角色却被全局
    提示词无声覆盖。修复后：preset system.md 优先。
    """
    from deeparche.product.orch.agents import AgentPreset

    work = tempfile.mkdtemp(prefix="cov_lvl_")
    ctx = make_ctx(work)
    ctx.prompts_cfg = {"framework_prompt": "全局框架提示词"}
    # 目标预设带 system_prompt
    target = AgentPreset(name="docs", description="文档智能体", mode="all",
                         system_prompt="文档角色提示词")
    ctx.agent_presets = {"docs": target}
    feedback = []
    ctx.emit = lambda t, l="info": feedback.append(t)
    reg = ToolRegistry()
    register_commands(reg)
    reg.find_command("/agent").handler(ctx, "docs")
    assert ctx.agent_prompt_text == "文档角色提示词", \
        f"智能体应优先于 [prompts]: {ctx.agent_prompt_text!r}"
    # 预设无提示词 → 回落 [prompts]
    ctx2 = make_ctx(work)
    ctx2.prompts_cfg = {"framework_prompt": "全局框架提示词"}
    ctx2.agent_presets = {"empty": AgentPreset(name="empty", mode="all")}
    ctx2.emit = lambda t, l="info": None
    reg2 = ToolRegistry()
    register_commands(reg2)
    reg2.find_command("/agent").handler(ctx2, "empty")
    assert ctx2.agent_prompt_text == "全局框架提示词", \
        f"无智能体提示词应回落 [prompts]: {ctx2.agent_prompt_text!r}"
    print("✅ 覆盖级别反转（智能体 > [prompts] > 默认 + 回落链）")



def test_agent_hooks_config_switch():
    """预设 hooks 声明 → /agent 切换时加载并替换 loop.hooks（2026-08-16 A2）。"""
    from deeparche.product.orch.agents import AgentPreset

    work = tempfile.mkdtemp(prefix="agent_hooks_")
    hooks_file = Path(work) / "preset_hook.py"
    hooks_file.write_text(
        "from deeparche.core.hooks import AgentHook\n"
        "class PresetHook(AgentHook):\n"
        "    def __init__(self):\n"
        "        super().__init__()\n"
        "        self.tag = 'preset-hook'\n",
        encoding="utf-8")
    ctx = make_ctx(work)
    ctx.agent_presets = {"hooked": AgentPreset(
        name="hooked", mode="all", hooks=["preset_hook.py:PresetHook"],
        path=Path(work))}
    ctx.emit = lambda t, l="info": None
    reg = ToolRegistry()
    register_commands(reg)
    reg.find_command("/agent").handler(ctx, "hooked")
    assert len(ctx.loop.hooks) == 1 and getattr(ctx.loop.hooks[0], "tag", "") == "preset-hook", \
        f"预设 hook 应加载并替换: {ctx.loop.hooks}"
    print("✅ 预设 hooks 声明 → /agent 切换加载替换（配置级 hook 通道）")


def test_new_command():
    """/new：开始新对话（原会话保留 + 上下文重置——2026-08-17 用户需求）。

    断言：新会话 id / turns 清空 / system 保留（人设不变）/ messages_log
    清空 / cost 重置（pricing 继承）/ checkpoint baseline 继承 /
    loop 行为配置保留（copy_from）。
    """
    work = tempfile.mkdtemp(prefix="new_")
    try:
        ctx = make_ctx(work)
        # P4 复核：/new 走真实事件存储（events.jsonl + 索引）——FakeMgr
        # 无事件能力，会掩盖真实后端缺陷。
        from deeparche.orch.session import FileSessionStore
        _sdir = Path(work) / "sessions"
        ctx.session_mgr = FileSessionStore(sessions_dir=_sdir)
        # 2026-08-18（提醒审计）：/new 有历史时显式确认——测试注入确认
        ctx.confirm = lambda prompt: True
        # 预置会话态（模拟有历史的会话）
        ctx.context.reset_with_turns([Turn(role="user", parts=[]),
                             Turn(role="assistant", parts=[])])
        ctx.messages_log = [{"role": "user", "content": "hi"}]
        ctx.session.checkpoint = {"baseline": "abc123", "points": []}
        old_sid = ctx.current_session_id
        feedback = []
        ctx.emit = lambda t, l="info": feedback.append(t)
        import gc
        import weakref
        old_loop = ctx.loop
        old_context = ctx.context
        ctx.hot_reload_ref = {
            "loop": old_loop, "components": ctx.components,
            "master_tools": ctx.master_tools}
        old_policy = old_loop.compaction
        old_policy_ref = (weakref.ref(old_policy)
                          if old_policy is not None else None)
        old_context_ref = weakref.ref(old_context)
        reg = ToolRegistry()
        register_commands(reg)
        reg.find_command("/new").handler(ctx, "")
        # 新会话 id + 状态重置
        assert ctx.current_session_id != old_sid, "应切换新会话 id"
        assert ctx.components.compaction is ctx.loop.compaction, \
            "/new 后 components.compaction 必须跟随新 loop"
        assert ctx.components.loop is ctx.loop
        assert ctx.hot_reload_ref["loop"] is ctx.loop
        assert ctx.hot_reload_ref["loop"] is not old_loop
        assert ctx.context.turns == [], f"turns 应清空: {ctx.context.turns}"
        assert ctx.messages_log == [], "messages_log 应清空"
        assert ctx.session.checkpoint.get("baseline") == "abc123", \
            "checkpoint baseline 应继承（快照世界延续）"
        assert ctx.session.checkpoint.get("points", []) == [], "检查点应清零"
        # cost 重置（新对象——pricing 继承）
        assert ctx.cost_tracker is not None
        # loop 行为配置保留（copy_from：doom/截断阈值）
        assert ctx.loop.doom_loop_warn_threshold == 3
        # 2026-12-05：/new 只切到 pending——无输入不得落盘 events/index/lock。
        assert ctx.pending_session is True
        _files = list(_sdir.glob("*/events.jsonl"))
        assert not _files, f"/new 无输入不得落盘: {_files}"
        assert not (Path(_sdir) / ctx.current_session_id).exists()
        new_line = next(
            (f for f in feedback if f.startswith("  已开始新对话:")), "")
        assert new_line.startswith(
            f"  已开始新对话: {ctx.current_session_id} "
            f"（原会话 {old_sid} 已收口——"), new_line
        del old_loop, old_context, old_policy
        gc.collect()
        if old_policy_ref is not None:
            assert old_policy_ref() is None, \
                "旧 policy 不应被产品 components 持有"
        assert old_context_ref() is None, "旧 context 不应被新 session 持有"
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ /new（新会话 id + 状态重置 + baseline 继承 + 无输入 pending 不落盘）")


def test_new_empty_session_resume_with_spec():
    """OUT-000603：/new 空会话（仅命令输入）带 spec，可 /sessions resume。"""
    from deeparche.core.context import SystemPromptSpec
    from deeparche.llm.pricing import CostTracker
    from deeparche.orch.session import FileSessionStore
    from deeparche.product.orch.actions.base import save_session
    from deeparche.product.orch.command_audit import run_command

    work = tempfile.mkdtemp(prefix="new_spec_resume_")
    try:
        ctx = make_ctx(work)
        ctx.work_dir = work
        ctx.cost_tracker = CostTracker(pricing=None)
        spec = SystemPromptSpec.from_sections({"identity": "sys-msg"})
        ctx.context.apply_system_spec(spec)
        ctx.session.system_message = spec.render()
        ctx.session_mgr = FileSessionStore(Path(work) / "sessions")
        ctx.confirm = lambda prompt: True
        ctx.messages_log = [{"role": "user", "content": "hi"}]
        ctx.hot_reload_ref = {
            "loop": ctx.loop, "components": ctx.components,
            "master_tools": ctx.master_tools}
        feedback = []
        ctx.emit = lambda t, l="info": feedback.append(str(t))
        reg = ToolRegistry()
        register_commands(reg)
        reg.find_command("/new").handler(ctx, "")
        sid = ctx.current_session_id
        # 仅命令输入：/help 走命令审计落 sys_command，再显式保存（空会话）。
        ctx.tools = reg
        run_command(ctx, reg.find_command("/help"), "")
        ctx.context.flush_event_journal()
        save_session(ctx)
        loaded = ctx.session_mgr.load_window(sid)
        saved_spec = SystemPromptSpec.from_dict(
            (loaded or {}).get("system_spec"))
        assert saved_spec is not None, (loaded or {}).get("system_spec")
        # 真实 /sessions resume 入口（含 spec gate + rebuild）。
        reg.find_command("/sessions").handler(ctx, f"resume main {sid}")
        assert ctx.current_session_id == sid, ctx.current_session_id
        assert ctx.context.spec is not None, "resume 后 Context 应保留 spec"
        assert ctx.context.spec.order == spec.order, ctx.context.spec.order
        assert ctx.context.spec.section("identity") != ""
        assert any("恢复会话" in f for f in feedback), feedback
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ /new 空会话真值 spec + /sessions resume")


def test_new_full_agent_tool_assembly_without_hot_reload():
    """/new 是完整工具装配：always-on 热重载仍加载当前 active agent tools。"""
    from deeparche.product.orch.agents import AgentCatalog
    from deeparche.orch.session import FileSessionStore

    work = tempfile.mkdtemp(prefix="new_agent_tools_")
    try:
        pdir = _write_agent(work, "toolbot", "工具智能体")
        tdir = pdir / "tools" / "probe_pkg"
        tdir.mkdir(parents=True)
        (tdir / "tool.toml").write_text(
            '[tool]\nname = "probe_pkg"\ntools = ["probe_tool"]\n'
            'entry = "entry.py:register"\ncommands = []\n',
            encoding="utf-8")
        (tdir / "entry.py").write_text(
            "def register(registry, *, work_dir, tools_config=None):\n"
            "    registry.add(name='probe_tool', description='probe',\n"
            "                 parameters={'type': 'object', 'properties': {}},\n"
            "                 fn=lambda: 'ok', read_only=True)\n",
            encoding="utf-8")
        (pdir / "agent.toml").write_text(
            '[agent]\nname = "toolbot"\ndescription = "工具智能体"\n'
            'mode = "all"\n'
            '[tools]\npaths = ["tools/probe_pkg/tool.toml"]\n',
            encoding="utf-8")

        catalog = AgentCatalog.discover(work)
        preset = catalog.resolve("toolbot")
        assert preset is not None
        ctx = make_ctx(work)
        ctx.agent_presets = catalog
        ctx.start_preset = preset
        ctx.agent_prompt_text = ""
        ctx.toml_config = {"tools": {}}
        ctx.session_mgr = FileSessionStore(Path(work) / "sessions")
        ctx.confirm = lambda prompt: True
        ctx.emit = lambda t, l="info": None
        old_loop = ctx.loop
        ctx.hot_reload_ref = {
            "loop": old_loop, "components": ctx.components,
            "master_tools": ctx.master_tools}
        reg = ToolRegistry()
        register_commands(reg)
        reg.find_command("/new").handler(ctx, "")
        assert "probe_tool" in ctx.tools.names, \
            f"/new 必须加载当前 agent 工具面: {ctx.tools.names}"
        assert "probe_tool" in ctx.loop.tools.names, ctx.loop.tools.names
        assert ctx.hot_reload_ref["loop"] is ctx.loop
        assert ctx.hot_reload_ref["loop"] is not old_loop
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ /new 完整工具装配（always-on 仍加载 active agent tools）")


# ============================================================
# 运行
# ============================================================


def test_resume_current_session_last():
    """/sessions resume main 选择器：当前会话置底（2026-08-17 R4c——恢复
    当前无意义——避免误选；稳定排序——其余保持 list_sessions 顺序）。"""
    work = tempfile.mkdtemp(prefix="resume_sort_")
    old = os.getcwd()
    os.chdir(work)
    try:
        ctx = make_ctx(work)

        class Meta:
            def __init__(self, sid, name, last_active):
                self.session_id = sid
                self.name = name
                self.last_active = last_active
                self.message_count = 1
                self.role = "default"

        # 命名优先 + 活跃倒序（list_sessions 语义）——当前会话 s2 应置底
        ctx.session_mgr = FakeMgr(sessions={})
        ctx.session_mgr.list_sessions = lambda: [
            Meta("s3", "命名", 300),
            Meta("s1", "", 200),
            Meta("s2", "", 100),   # 当前会话
        ]
        ctx.current_session_id = "s2"
        picked = {}
        ctx.select = lambda title, options: picked.update(options=options) or None
        feedback = []
        ctx.emit = lambda t, l="info": feedback.append(t)
        from deeparche.product.orch.actions import cmd_sessions
        cmd_sessions(ctx, "resume main")
        # 选择器收到的顺序：命名优先 + 活跃倒序（s3→s1），当前 s2 置底
        order = [sid for sid, _, _ in picked["options"]]
        assert order == ["s3", "s1", "s2"], f"当前会话应置底: {order}"
    finally:
        os.chdir(old)
        shutil.rmtree(work, ignore_errors=True)
    print("✅ /sessions resume main 选择器（命名优先 + 活跃倒序 + 当前会话置底）")


def test_agent_switch_sampling_override_no_model():
    """0.50.0 D24/D25：/agent 不再指定模型；sampling 覆盖按当前模型重解析。

    回归锁（2026-10-19/20）：切换仍走 `/model` 同一实现（loop.capabilities /
    checkpoint 同步）；模型不变（agent 配置无 model 字段）。
    """
    import deeparche.orch.providers as prov_mod
    work = tempfile.mkdtemp(prefix="agent_s_")
    old = os.getcwd()
    os.chdir(work)
    try:
        # 合法预设：仅采样覆盖
        ok_dir = os.path.join(work, ".deeparche", "agents", "sampling-agent")
        os.makedirs(ok_dir, exist_ok=True)
        with open(os.path.join(ok_dir, "agent.toml"), "w",
                  encoding="utf-8") as f:
            f.write('[agent]\nname = "sampling-agent"\n'
                    'description = "采样覆盖"\nmode = "all"\n'
                    'temperature = 0.1\n')
        # 非法 `[agent] model`：预设发现跳过（不再有 agent 模型配置面）
        bad_dir = os.path.join(work, ".deeparche", "agents", "model-agent")
        os.makedirs(bad_dir, exist_ok=True)
        with open(os.path.join(bad_dir, "agent.toml"), "w",
                  encoding="utf-8") as f:
            f.write('[agent]\nname = "model-agent"\n'
                    'description = "模型覆盖"\nmode = "all"\n'
                    'model = "mimo-v2.5-pro"\n')
        from deeparche.product.orch.agents import discover_presets

        presets = discover_presets(work)
        assert "sampling-agent" in presets, presets
        assert "model-agent" not in presets, \
            "agent 配置指定 model 必须 fail-visible（预设跳过）"

        calls = []
        orig = prov_mod.rebuild_llm
        prov_mod.rebuild_llm = lambda components, spec, model, **kw: \
            calls.append({"model": model, **kw})
        try:
            ctx = make_ctx(work, confirm_result=True)
            ctx.agent_presets = presets
            ctx.context.reset_with_turns([])
            class FakeSpec:
                id = "deepseek"
            ctx.providers = {"deepseek": FakeSpec()}
            ctx.provider = "deepseek"
            ctx.components.llm.adapter = type("A", (), {
                "model": "deepseek-flash", "thinking": None,
                "max_output_tokens": 393216,
                "sampling": type("S", (), {
                    "merge": lambda self, o: o})()})()
            ctx.components.compaction = type("C", (), {"max_tokens": 0})()
            ctx.cost_presets = {}
            ctx.emit = lambda t, l="info": None
            reg = ToolRegistry()
            register_commands(reg)
            reg.find_command("/agent").handler(ctx, "sampling-agent")
            assert calls, "sampling 覆盖应重建 LLM"
            assert calls[0]["model"] == "deepseek-flash", \
                f"模型必须保持当前会话模型（agent 不再指定模型）: {calls}"
            assert calls[0]["sampling"].temperature == 0.1, calls[0]["sampling"]
            assert calls[0].get("max_output_tokens") == 393216, calls[0]
            assert ctx.max_output_tokens == 393216, ctx.max_output_tokens
            assert ctx.start_preset.name == "sampling-agent", "应切换成功"
            assert ctx.loop.capabilities is not None, "loop.capabilities 必须被更新"
            assert ctx.session.checkpoint.get("model") == "deepseek-flash", \
                ctx.session.checkpoint
        finally:
            prov_mod.rebuild_llm = orig
    finally:
        os.chdir(old)
        shutil.rmtree(work, ignore_errors=True)
    print("✅ /agent 切换 sampling（无模型配置；模型参数按当前模型重解析）")


def test_provider_switch_re_resolves_model_params():
    """/provider 切换后**模型参数按新模型重解析**（回归锁——2026-10-19）。

    缺陷（实测）：`_switch_provider_model` 把**会话已解析值**当 `cli` 覆盖传给
    `resolve_model_config`——而 `cli` 的契约是"None = 未显式指定"。于是旧模型的
    值压过新模型的能力表：
      · `max_output_tokens`：deepseek-flash(393216) → 切到 mimo 后仍 393216
        ⇒ 400 `max_tokens is too large: 393216`（该模型上限 131072）
      · `thinking_effort`：也沿用旧值（实测 `/provider mimo` 后仍显示 on (low)）
    本测试锁定：切到 mimo-v2.5-pro（MODEL_LIMITS 上限 131072）后，`rebuild_llm`
    必须收到 **131072**（不是 393216），且 `ctx.*` 同步为新模型的值。
    """
    import deeparche.orch.providers as prov_mod
    work = tempfile.mkdtemp(prefix="prov_sw_")
    old = os.getcwd()
    os.chdir(work)
    try:
        calls = []
        orig = prov_mod.rebuild_llm
        prov_mod.rebuild_llm = lambda components, spec, model, **kw: \
            calls.append({"model": model, **kw})
        try:
            ctx = make_ctx(work, confirm_result=True)

            class FakeSpec:
                id = "mimo"
                display = "MiMo"
                base_url = "https://api.xiaomimimo.com"
                api_key = "sk-fake"
                protocol = "compatible"
                append_suffix = True
                timeout = 120.0
                max_retries = 3
                pricing = {}
                models = ["mimo-v2.5-pro"]
                default_model = "mimo-v2.5-pro"
            # 当前会话：deepseek-flash（上限 393216）+ 旧档位 max——都是"陈旧值"
            ctx.providers = {"mimo": FakeSpec()}
            ctx.provider = "deepseek"
            ctx.components.llm.adapter = type("A", (), {
                "model": "deepseek-flash", "thinking": None,
                "max_output_tokens": 393216,
                "sampling": type("S", (), {
                    "merge": lambda self, o: o})()})()
            ctx.components.compaction = type("C", (), {"max_tokens": 0})()
            ctx.max_output_tokens = 393216
            ctx.context_window = 1048576
            ctx.thinking_effort = "max"
            ctx.cost_presets = {}
            ctx.session.checkpoint.pop("thinking_effort", None)  # 用户没显式选过档位
            feedback = []
            ctx.emit = lambda t, l="info": feedback.append(t)
            reg = ToolRegistry()
            register_commands(reg)
            reg.find_command("/provider").handler(ctx, "mimo")
            assert calls, "应发生 rebuild_llm"
            assert calls[0]["model"] == "mimo-v2.5-pro", calls[0]
            got = calls[0].get("max_output_tokens")
            assert got == 131072, \
                (f"必须按**新模型**重解析输出上限（mimo-v2.5-pro=131072），"
                 f"实际 {got}（393216 = 旧模型陈旧值 ⇒ 供应商 400 的根因）")
            assert calls[0]["thinking"].effort == "high", calls[0]["thinking"]
            assert ctx.max_output_tokens == 131072, ctx.max_output_tokens
            assert ctx.thinking_effort == "high", ctx.thinking_effort
            # OUT-000230：/provider 回执使用 compact 能力投影（含 protocol）
            receipt = "\n".join(feedback)
            assert "protocol: compatible" in receipt, receipt
            assert "modalities: text" in receipt, receipt
            assert "context_window:" in receipt, receipt
            assert "max_output_tokens: 131072" in receipt, receipt
            assert "thinking: on (high)" in receipt, receipt
            # 2026-10-20（装配链审计 F2/F4/F5）：`/provider` `/model` 路径的
            # H3（媒体门控）/ H5（active_spec）/ H6（checkpoint）一并回写
            assert ctx.loop.capabilities is not None, "loop.capabilities 必须被更新"
            assert ctx.active_spec is ctx.providers["mimo"], ctx.active_spec
            assert ctx.session.checkpoint.get("model") == "mimo-v2.5-pro", \
                ctx.session.checkpoint
            assert ctx.session.checkpoint.get("provider") == "mimo", \
                ctx.session.checkpoint
        finally:
            prov_mod.rebuild_llm = orig
    finally:
        os.chdir(old)
        shutil.rmtree(work, ignore_errors=True)
    print("✅ /provider 切换后模型参数按新模型重解析（输出上限/档位不沿用旧模型）")


def test_provider_switch_keeps_explicit_thinking_effort():
    """/provider 切换**保留用户显式选过的**思考档位（`/thinking` 的会话级持久化）。

    与上一条配对：模型参数要重解析，但用户显式选过的档位不该被模型默认覆盖。
    判据 = `session.checkpoint["thinking_effort"]` 存在（只有 `/thinking` 会写它）。
    """
    import deeparche.orch.providers as prov_mod
    work = tempfile.mkdtemp(prefix="prov_eff_")
    old = os.getcwd()
    os.chdir(work)
    try:
        calls = []
        orig = prov_mod.rebuild_llm
        prov_mod.rebuild_llm = lambda components, spec, model, **kw: \
            calls.append({"model": model, **kw})
        try:
            ctx = make_ctx(work, confirm_result=True)

            class FakeSpec:
                id = "mimo"
                display = "MiMo"
                base_url = "https://api.xiaomimimo.com"
                api_key = "sk-fake"
                protocol = "compatible"
                append_suffix = True
                timeout = 120.0
                max_retries = 3
                pricing = {}
                models = ["mimo-v2.5-pro"]
                default_model = "mimo-v2.5-pro"
            ctx.providers = {"mimo": FakeSpec()}
            ctx.provider = "deepseek"
            ctx.components.llm.adapter = type("A", (), {
                "model": "deepseek-flash", "thinking": None,
                "max_output_tokens": 393216,
                "sampling": type("S", (), {
                    "merge": lambda self, o: o})()})()
            ctx.components.compaction = type("C", (), {"max_tokens": 0})()
            ctx.cost_presets = {}
            ctx.session.checkpoint["thinking_effort"] = "low"   # 用户显式选过
            ctx.emit = lambda t, l="info": None
            reg = ToolRegistry()
            register_commands(reg)
            reg.find_command("/provider").handler(ctx, "mimo")
            assert calls and calls[0]["thinking"].effort == "low", calls
        finally:
            prov_mod.rebuild_llm = orig
    finally:
        os.chdir(old)
        shutil.rmtree(work, ignore_errors=True)
    print("✅ /provider 切换保留用户显式选过的思考档位（checkpoint 有值时）")


def test_name_preserves_session_fields():
    """/name 单源落盘：改名不丢 system/checkpoint（2026-09-10 Phase 1 修复）。

    此前 cmd_name 直接 session_mgr.save 只传 name——system_prompt/cost
    被覆盖为空（重命名后无法 resume 的隐患）。
    """
    from deeparche.product.orch.actions import cmd_name

    work = tempfile.mkdtemp(prefix="name_")
    try:
        ctx = make_ctx(work)
        ctx.session.system_message = "SYS-KEEP"
        ctx.messages_log = [{"role": "user", "content": "hi"}]
        ctx.session.checkpoint = {"baseline": "b"}
        cmd_name(ctx, "我的会话")
        assert ctx.session_mgr.saved, "应有落盘"
        sid, msgs, kw = ctx.session_mgr.saved[-1]
        assert kw.get("name") == "我的会话", kw
        assert kw.get("system_prompt") == "SYS-KEEP", kw
        _cp = kw.get("checkpoint") or {}
        assert _cp.get("baseline") == "b", kw
        assert "context_events" not in _cp, kw  # retired-symbol-allow
        assert _cp.get("usage_ledger") == {}, kw
        print("✅ /name 单源落盘（改名保留 system/checkpoint——不覆盖为空）")
    finally:
        shutil.rmtree(work, ignore_errors=True)



def test_sessions_rename_requires_exact_id():
    """/sessions rename <完整id> <名称>：改**任意**会话名——单一命令源。

    判据：
    - 完整 id → 改名落到该会话（不落到当前会话）；
    - 唯一前缀 → **不自动选择**，列候选并拒绝；
    - **歧义**前缀（多个匹配）→ 列候选并拒绝（绝不静默改错会话）；
    - 未命中 → 拒绝改名；
    - 多词名称 → 第二词起整体作为名称。
    """
    from deeparche.product.orch.actions import cmd_sessions

    work = tempfile.mkdtemp(prefix="nameid_")
    try:
        ctx = make_ctx(work)
        feedback: list[str] = []
        ctx.emit = lambda text, level="info": feedback.append(str(text))

        class Meta:
            def __init__(self, sid, name=""):
                self.session_id, self.name = sid, name
                self.last_active = 0

        ctx.session_mgr.list_sessions = lambda: [
            Meta("abcd1234ef", "旧名"), Meta("abcd9999xx", "另一个"), Meta("zz998877")]
        called = {}
        ctx.session_mgr.set_name = (
            lambda sid, name: called.update(sid=sid, name=name) or True)

        cmd_sessions(ctx, "rename abcd1234ef 新名字")
        assert called.get("sid") == "abcd1234ef", called
        assert called.get("name") == "新名字", called
        # ID 与中文括号之间有一个空格（双击 id 不连带括号）
        assert feedback == ["  会话已命名为: 新名字 （abcd1234）"], feedback

        # 纯中文 + 全角括号保持原样（不机械加空格）；错误码不变
        ctx.session_mgr.set_name = lambda sid, name: False
        feedback.clear()
        failed = cmd_sessions(ctx, "rename abcd1234ef 失败名")
        assert failed.code == "write_failed", failed
        assert feedback == ["  命名失败（会话不存在或不可写）: abcd1234ef"], feedback
        ctx.session_mgr.set_name = (
            lambda sid, name: called.update(sid=sid, name=name) or True)

        called.clear()
        feedback.clear()
        cmd_sessions(ctx, "rename zz99 唯一前缀名")
        assert not called, f"唯一前缀不得改名：{called}"
        text = "\n".join(feedback)
        assert "完整会话 id" in text and "zz998877" in text, text

        called.clear()
        feedback.clear()
        cmd_sessions(ctx, "rename abcd 歧义名")
        assert not called, f"歧义前缀不得改名：{called}"
        text = "\n".join(feedback)
        assert "2 个候选" in text and "abcd1234ef" in text and "abcd9999xx" in text, text

        called.clear()
        cmd_sessions(ctx, "rename nope 未命中")
        assert not called, f"未命中不得改名：{called}"

        called.clear()
        ctx.current_session_id = "zz998877"     # 当前会话 ⇒ 无缩略 id 后缀
        cmd_sessions(ctx, "rename zz998877 带 空格 的名字")
        assert called.get("sid") == "zz998877", called
        assert called.get("name") == "带 空格 的名字", called
        assert feedback[-1] == "  会话已命名为: 带 空格 的名字", feedback

        ids: list[str] = []
        ctx.emit = lambda text, level="info": ids.append(str(text))
        cmd_sessions(ctx, "list --ids")
        assert ids[:3] == ["abcd1234ef", "abcd9999xx", "zz998877"], ids
        print("✅ /sessions rename（完整id/唯一前缀拒绝/歧义/未命中/多词名）+ list --ids")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_sessions_delete_requires_exact_id():
    """/sessions delete：只接受完整 id；前缀列候选；recent:N 已移除。"""
    from deeparche.product.orch.actions import cmd_sessions

    work = tempfile.mkdtemp(prefix="sessions_del_")
    try:
        ctx = make_ctx(work)
        feedback: list[str] = []
        ctx.emit = lambda text, level="info": feedback.append(str(text))
        ctx.current_session_id = "cur"

        class Meta:
            def __init__(self, sid, name=""):
                self.session_id, self.name = sid, name
                self.last_active = 0
                self.message_count = 1
                self.role = "default"

        ctx.session_mgr.list_sessions = lambda: [
            Meta("abcd1234ef", "待删"), Meta("abcd9999xx", "另一个")]
        deleted: list[str] = []
        ctx.session_mgr.delete = lambda sid: deleted.append(sid) or True
        prompts: list[str] = []
        ctx.confirm = lambda prompt: prompts.append(prompt) or True

        result = cmd_sessions(ctx, "delete recent:1")
        assert result.ok is False and not deleted, (result, deleted)
        assert "批量删除已移除" in "\n".join(feedback), feedback

        feedback.clear()
        result = cmd_sessions(ctx, "delete abcd1234")
        assert result.ok is False and not deleted, (result, deleted)
        text = "\n".join(feedback)
        assert "完整会话 id" in text and "abcd1234ef" in text, text

        feedback.clear()
        result = cmd_sessions(ctx, "delete abcd1234ef")
        assert result.ok is True and deleted == ["abcd1234ef"], (result, deleted)
        assert feedback[-1] == "  已删除会话 abcd1234ef （含全部产物）", feedback
        assert prompts and "abcd1234ef" in prompts[0], prompts

        # 当前会话：拒绝删除 + 错误码不变 + ID 后有一个空格
        deleted.clear()
        ctx.current_session_id = "abcd9999xx"
        result = cmd_sessions(ctx, "delete abcd9999xx")
        assert result.code == "current_session" and not deleted, (result, deleted)
        assert feedback[-1].startswith(
            "  拒绝删除当前会话 abcd9999xx （仍在内存中——"), feedback
        print("✅ /sessions delete（完整id + 确认；前缀候选拒绝；recent 移除）")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_resume_requires_exact_id():
    """/sessions resume 显式引用：唯一前缀也不自动恢复，列候选并拒绝。"""
    from deeparche.product.orch.actions import cmd_sessions

    work = tempfile.mkdtemp(prefix="resume_prefix_")
    try:
        ctx = make_ctx(work)
        feedback: list[str] = []
        ctx.emit = lambda text, level="info": feedback.append(str(text))
        ctx.current_session_id = "cur"

        class Meta:
            def __init__(self, sid, name=""):
                self.session_id, self.name = sid, name
                self.last_active = 0
                self.message_count = 1
                self.role = "default"

        ctx.session_mgr.list_sessions = lambda: [
            Meta("abcd1234ef", "甲"), Meta("abcd9999xx", "乙")]
        recovered: list[str] = []
        ctx.session_mgr.recover_window = (
            lambda sid: recovered.append(sid) or None)

        result = cmd_sessions(ctx, "resume main abcd")
        assert result.ok is False and not recovered, (result, recovered)
        assert ctx.current_session_id == "cur", ctx.current_session_id
        text = "\n".join(feedback)
        assert "完整会话 id" in text and "abcd1234ef" in text, text
        print("✅ /sessions resume 显式引用（前缀候选拒绝，不恢复不切会话）")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_name_no_arg_keeps_current_view():
    """`/name` 无参：仍显示**当前会话名** + 用法（子菜单补齐不改无参语义）。

    2026-10-17：`/name` 位 0 声明了候选源（会话 id 前缀）——候选**仅是提示**，
    无参路径读的仍是同一份既有数据面（`session_mgr.list_sessions`），且**不落盘**
    （无参不是一次改名）。本用例把"逐字保持"钉住（含未命名分支）。
    """
    from deeparche.product.orch.actions import cmd_name

    work = tempfile.mkdtemp(prefix="name_noarg_")
    try:
        ctx = make_ctx(work)

        class Meta:
            def __init__(self, sid, name):
                self.session_id, self.name = sid, name

        ctx.current_session_id = "s1"
        ctx.session_mgr.list_sessions = lambda: [Meta("s1", "我的会话")]
        feedback = []
        ctx.emit = lambda t, l="info": feedback.append(t)
        cmd_name(ctx, "")
        joined = "\n".join(feedback)
        assert "当前会话名称: 我的会话" in joined, joined
        assert "用法: /name <名称>" in joined, joined
        assert not ctx.session_mgr.saved, "无参不得落盘（无参不是改名）"
        # 未命名会话：同一路径的另一分支（不得因新候选而改变）
        ctx.session_mgr.list_sessions = lambda: [Meta("s1", "")]
        feedback.clear()
        cmd_name(ctx, "")
        assert "当前会话未命名" in "\n".join(feedback), feedback
        print("✅ /name 无参（当前会话名 + 用法——语义逐字保持，且不落盘）")
    finally:
        shutil.rmtree(work, ignore_errors=True)


# ============================================================
# /skills 子菜单（2026-10-17 子命令补齐）
# ============================================================

def test_resume_rejects_missing_spec_sessions():
    """旧会话（无 SystemPromptSpec）→ /sessions resume 可见拒绝。"""
    work = tempfile.mkdtemp(prefix="resume_reject_")
    try:
        ctx = make_ctx(work)
        feedback = []
        ctx.emit = lambda t, l="info": feedback.append(str(t))
        before = ctx.current_session_id
        ctx.session_mgr = FakeMgr(sessions={
            "nospec": {"system_prompt": "SYS", "messages": [],
                       "events": [], "checkpoint": {}},
        })
        from deeparche.orch.session import SessionMeta
        ctx.session_mgr.list_sessions = lambda: [
            SessionMeta("nospec", "default", 0.0, 0.0, 1)]
        reg = ToolRegistry()
        register_commands(reg)
        reg.find_command("/sessions").handler(ctx, "resume main nospec")
        assert any("SystemPromptSpec" in f for f in feedback), feedback
        assert ctx.current_session_id == before, "拒绝恢复不得切换会话"
        print("✅ /sessions resume：旧会话可见拒绝且不切换会话")
    finally:
        shutil.rmtree(work, ignore_errors=True)


def test_persistent_crud():
    """0.45.8：/persistent list/show/add/set/remove + 预算 + system 只读。"""
    from deeparche.builtin.persistent_tool import register_persistent_tools
    from deeparche.core.context import SystemPromptSpec

    ctx = ContextManager(
        "SYS", spec=SystemPromptSpec.from_sections({"identity": "SYS"}))
    ctx.inject_persistent("系统注记", level="system")

    class _CmdCtx:
        def __init__(self):
            self.context = ctx
            self.out = []

        def emit(self, text, level="info"):
            self.out.append(str(text))

    c = _CmdCtx()
    reg = ToolRegistry()
    register_persistent_tools(
        reg, lambda: ctx, max_tokens=32, total_max_tokens=8)
    cmd = reg.find_command("/persistent").handler

    cmd(c, "add 用户注记")
    assert any("已添加 [user]" in o for o in c.out), c.out
    eid = [p for p in ctx.list_persistent() if p["text"] == "用户注记"][0]["id"]

    c.out.clear(); cmd(c, "list --ids")
    assert eid in c.out and all("[" not in x for x in c.out), c.out

    c.out.clear(); cmd(c, f"show {eid}")
    assert any("用户注记" in o for o in c.out), c.out

    c.out.clear(); cmd(c, f"set {eid} 更新注记")
    assert any("已更新" in o for o in c.out), c.out
    assert any(p["id"] == eid and p["text"] == "更新注记"
               for p in ctx.list_persistent())

    c.out.clear(); cmd(c, "remove nope")
    assert any("未找到" in o for o in c.out), c.out

    system_id = [p for p in ctx.list_persistent()
                 if p["level"] == "system"][0]["id"]
    c.out.clear(); cmd(c, f"remove {system_id}")
    assert any("只读" in o for o in c.out), c.out
    c.out.clear(); cmd(c, f"set {system_id} 改")
    assert any("只读" in o for o in c.out), c.out

    c.out.clear(); cmd(c, "add " + "长" * 100)
    assert any("超限" in o for o in c.out), c.out

    c.out.clear(); cmd(c, "add " + "填" * 20)
    assert any("总量超限" in o for o in c.out), c.out

    c.out.clear(); cmd(c, f"remove {eid}")
    assert any("已删除" in o for o in c.out), c.out
    print("✅ /persistent CRUD（show/add/set/remove + 预算 + system 只读）")


def test_persistent_id_stable_across_resume():
    """D1：checkpoint persistent id 跨 resume 稳定；旧 id show/set/remove 可用。"""
    from deeparche.builtin.persistent_tool import register_persistent_tools
    from deeparche.tests.support.context_fixture import (
        context_from_messages, prompt_spec_dict)

    work = tempfile.mkdtemp(prefix="persistent_resume_")
    old = os.getcwd()
    os.chdir(work)
    try:
        ctx = make_ctx(work)
        hist = [{"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello"}]
        hc = context_from_messages("sys-msg", hist)
        eid = hc.inject_persistent("用户注记", level="user")
        # checkpoint 条目来自 Context（与 turn.py/base.py 保存单源同形）；
        # 额外放入缺 id / 损坏 id 条目，验证防御性重生成。
        persistent = hc.list_persistent() + [
            {"level": "user", "text": "缺 id 注记"},
            {"id": "corrupt", "level": "user", "text": "坏 id 注记"},
        ]
        assert persistent[0]["id"] == eid, persistent
        ctx.session_mgr = FakeMgr(sessions={
            "persistent-id": {
                "system_prompt": "sys-msg",
                "system_spec": prompt_spec_dict("sys-msg"),
                "messages": hist,
                "cost_data": {},
                "events": [e.to_dict() for e in hc.events],
                "checkpoint": {"revert_stack": [], "name": None,
                               "persistent": persistent},
            },
        })
        feedback = []
        ctx.emit = lambda t, l="info": feedback.append(t)
        reg = ToolRegistry()
        register_commands(reg)
        register_persistent_tools(reg, lambda: ctx.context)
        result = reg.find_command("/sessions").handler(
            ctx, "resume main persistent-id")
        assert result.ok, (result, feedback)
        assert ctx.current_session_id == "persistent-id"
        entries = {p["text"]: p for p in ctx.context.list_persistent()}
        assert len(entries) == 3, entries
        assert entries["用户注记"]["id"] == eid, \
            "resume 后 persistent id 必须稳定"
        for text in ("缺 id 注记", "坏 id 注记"):
            rid = entries[text]["id"]
            assert len(rid) == 12 and all(c in "0123456789abcdef"
                                          for c in rid), entries[text]
        assert entries["坏 id 注记"]["id"] != "corrupt", entries
        # 原 id 的 show/set/remove 在 resume 后仍可用（命令层）
        cmd = reg.find_command("/persistent").handler
        feedback.clear(); cmd(ctx, f"show {eid}")
        assert any("用户注记" in o for o in feedback), feedback
        feedback.clear(); cmd(ctx, f"set {eid} 更新后的注记")
        assert any("已更新" in o for o in feedback), feedback
        assert ctx.context.list_persistent()[0]["id"] == eid
        feedback.clear(); cmd(ctx, f"remove {eid}")
        assert any("已删除" in o for o in feedback), feedback
        assert eid not in [p["id"] for p in ctx.context.list_persistent()]
        # 分支继承同样保留原 id/level/managed_by（from_branch 与主/子同一恢复
        # 函数）；缺/坏 id 同样重生成。
        branch = ContextManager.from_branch(
            "SYS", [], next_seq=1, persistent=[
                {"id": eid, "level": "user", "text": "用户注记",
                 "managed_by": "goal:g1"},
                {"level": "system", "text": "缺 id 注记"},
                {"id": "corrupt", "level": "user", "text": "坏 id 注记"},
            ])
        branch_entries = {p["text"]: p for p in branch.list_persistent()}
        assert len(branch_entries) == 3, branch_entries
        assert branch_entries["用户注记"]["id"] == eid, branch_entries
        assert branch_entries["用户注记"]["level"] == "user", branch_entries
        assert branch_entries["用户注记"]["managed_by"] == "goal:g1", \
            branch_entries
        for text in ("缺 id 注记", "坏 id 注记"):
            rid = branch_entries[text]["id"]
            assert len(rid) == 12 and all(c in "0123456789abcdef"
                                          for c in rid), branch_entries
        assert branch_entries["坏 id 注记"]["id"] != "corrupt", branch_entries
    finally:
        os.chdir(old)
        shutil.rmtree(work, ignore_errors=True)
    print("✅ D1：persistent id 跨 resume 稳定（show/set/remove + 缺/坏 id 重生成）")


def test_skills_command_subcommands():
    """/skills 子命令分发（list/search/count/changes/show）——**只打印不注入**。

    背景（2026-10-17 子菜单补齐）：此前 handler **完全忽略 `arg`** ⇒
    `/skills show <名>` 被静默当成无参、永远输出全量列表。现补齐show 子命令，
    全部**薄封装既有实现**（与 `skill_*` 工具同源同一函数——不新写渲染）。

    本用例经**真实 `SkillManager`**（临时目录）跑真实渲染路径：假体必须另写
    一套期望值（"同一概念两套定义"，正是本仓库反复付代价的形态）。

    红线断言：技能对模型的可见性只有「工具描述 + `skill_get`」——本命令
    **不得**让模型感知（不改 `context`、不设 `request_run`、不写 `messages`）。
    """
    import tempfile as _tf
    from pathlib import Path as _P

    from deeparche.builtin.skills import SkillManager, register_skill_tools

    with _tf.TemporaryDirectory() as tmp:
        root = _P(tmp) / "skills"
        for name, desc, body in (("my-skill", "测试技能", "技能内容ABC"),
                                 ("other-skill", "另一个技能", "内容XYZ")):
            (root / name).mkdir(parents=True, exist_ok=True)
            (root / name / "SKILL.md").write_text(
                f"---\nname: {name}\ndescription: {desc}\n---\n{body}\n",
                encoding="utf-8")
        mgr = SkillManager(directories=[str(root)], work_dir=str(root))
        mgr.discover()                        # 首次 = 基线（不记变更）

        reg = ToolRegistry()
        register_skill_tools(reg, mgr)        # /skills 与 skill_* 同源注册
        handler = reg.find_command("/skills").handler

        ctx = make_ctx(str(root))
        out: list[tuple[str, str]] = []
        levels: list[str] = []
        ctx.emit = lambda text, level="info": out.append((text, level))
        # 注入面快照（红线：本命令不得动这三处）
        turns_before = list(ctx.context.turns)
        events_before = ctx.context.events

        def run(arg: str) -> list[str]:
            out.clear()
            levels.clear()
            handler(ctx, arg)
            levels.extend(lv for _t, lv in out)
            return [t for t, _lv in out]

        # ① 无参 = list（**逐字保持**既有行为：两空格缩进 + 全量清单）
        no_arg = run("")
        assert no_arg and all(x.startswith("  ") for x in no_arg), no_arg
        assert any("my-skill" in x for x in no_arg), no_arg
        assert any("other-skill" in x for x in no_arg), no_arg
        # ② `list` 与无参**逐字同输出**（路径单一——同一渲染函数）
        assert run("list") == no_arg, "list 必须与无参同源同输出"
        # ③ search：命中（名称优先——既有 _render_search 语义）/ 未命中可见
        hit = run("search 测试")
        assert any("my-skill" in x for x in hit), hit
        assert not any("other-skill" in x for x in hit), hit
        assert any("没有找到" in x for x in run("search 不存在的词")), "未命中须可见"
        # ④ count：可读数量（用户视角文案）
        assert run("count") == [f"已注册技能：{mgr.count()} 个"], out
        # ⑤ changes：空态 → 录一次真实变更（discover diff）后再查
        assert any("暂无技能变更记录" in x for x in run("changes")), out
        (root / "third-skill").mkdir()
        (root / "third-skill" / "SKILL.md").write_text(
            "---\nname: third-skill\ndescription: 第三个\n---\n内容Q\n",
            encoding="utf-8")
        mgr.discover()                        # 二扫 = 与上次 diff ⇒ 入账
        chg = run("changes")
        assert any("added: third-skill" in x for x in chg), chg
        # ⑥ get：正文 + 基准目录 + 资源清单（`load_skill` 整段文本原样打印）
        got = run("show my-skill")
        assert any("技能内容ABC" in x for x in got), got
        assert any("Base directory for this skill" in x for x in got), got
        quoted = run('show "my-skill"')      # F2/C4：引号名称同样命中
        assert any("技能内容ABC" in x for x in quoted), quoted
        # ⑥b show 未知名：不抛——走 load_skill 的指引文本（含可用技能，可自纠）
        unknown = run("show nope-xyz")
        assert any("not found" in x and "my-skill" in x for x in unknown), unknown
        # ⑦ 缺参：可见用法提示（show / search 各自点明）
        assert any("用法" in x and "show" in x for x in run("show")), out
        assert any("用法" in x and "search" in x for x in run("search")), out
        # ⑧ 未知子命令：可见报错 + 列出可用子命令（**不回退 list**）
        bad = run("bogus")
        assert any("未知子命令" in x and "search" in x and "count" in x
                   and "show" in x for x in bad), bad
        assert set(levels) == {"err"}, f"未知子命令须为可见错误级别：{levels}"
        # ⑨ 红线：不注入、不让模型感知
        assert ctx.request_run is None, "命令不得设 request_run（否则驱动模型）"
        assert ctx.context.turns == turns_before == [], "上下文消息不得被改"
        assert ctx.context.events == events_before, "不得注入/追加事件"
        assert ctx.messages_log == [], "不得写入 messages 日志"
    print("✅ /skills 子菜单（list/search/count/changes/show + 未知子命令可见"
          " + 缺参提示 + 只打印不注入）")


def test_fork_keeps_compaction_policy():
    """0.43.1 P1-1：/sessions fork 复用同一 loop，不误换 compaction。"""
    work = tempfile.mkdtemp(prefix="fork_comp_")
    try:
        ctx = make_ctx(work)
        old_loop = ctx.loop
        old_policy = old_loop.compaction
        feedback = []
        ctx.emit = lambda t, l="info": feedback.append(t)
        reg = ToolRegistry()
        register_commands(reg)
        reg.find_command("/sessions").handler(ctx, "fork")
        assert ctx.loop is old_loop, "/sessions fork 不得替换 loop"
        assert ctx.components.compaction is old_policy, \
            "/sessions fork 不得新建/切换 compaction policy"
        assert ctx.components.loop is old_loop
        assert any("已分叉新会话" in f for f in feedback), feedback
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ /sessions fork 保持同一 loop/compaction policy")


def test_revert_hierarchy_modes():
    """/revert 层级（2026-12-01）：status / both / context / files / undo。

    判据（用户裁定：显式层级，零兼容）：
    - 根 `/revert` 无参只显示 status/usage，**不执行回退**；
    - `both`：文件 + 对话都回滚；`context`：文件一个不动；`files`：对话不动；
    - `status` 只读显示栈（scope/target/files/messages/undoable/next undo）；
    - 旧 `--context-only/--files-only` 与裸数字模式 ⇒ **user_error** 且什么都不做；
    - `undo` 无参默认 1（与 target 缺省一致）。
    """
    import shutil as _sh
    if _sh.which("git") is None:
        print("  [跳过] git 不可用")
        return
    from deeparche.product.orch.actions.revert import cmd_sessions_revert
    from deeparche.product.orch.revert import (
        begin_turn_snapshot, record_turn_snapshot,
    )

    def scenario():
        work = tempfile.mkdtemp(prefix="revhier_")
        ctx = make_ctx(work, confirm_result=True, with_snapshot=True)
        repo = ctx.components.checkpoint
        base = repo.baseline()
        # T4：回滚坐标 = EventLog（event_id/seq）——上下文必须有真实事件
        from deeparche.core.types import Part, Turn
        from deeparche.orch.transcript import DisplayProjector, turn_dicts
        ctx.context.add_user("任务")
        ctx.context.add_assistant(Turn(role="assistant", parts=[Part(
            type="tool_call", tool_call_id="c1", tool_name="write",
            tool_arguments={"path": "out1.txt", "content": "v1"})]))
        ctx.context.add_tool_result("c1", "write", "ok")
        ctx.messages_log = turn_dicts(DisplayProjector.project(ctx.context.events))
        ctx.session.checkpoint = {"baseline": base}
        begin_turn_snapshot(ctx.session.checkpoint, ctx.components,
                            ctx.context.events[-1].seq)
        _w(work, "out1.txt", "v1")
        record_turn_snapshot(ctx.session.checkpoint, ctx.components,
                             ctx.context.events[-1].seq)
        _w(work, "out1.txt", "changed")      # 回退前的工作区状态
        out: list[str] = []
        ctx.emit = lambda t, l="info": out.append(t)
        return work, ctx, out

    def _w(work, rel, content):
        with open(os.path.join(work, rel), "w", encoding="utf-8") as f:
            f.write(content)

    def _read(work):
        p = os.path.join(work, "out1.txt")
        if not os.path.exists(p):
            return None
        with open(p, encoding="utf-8") as f:
            return f.read()

    # ① context：文件不动 + 对话截断 + 如实文案
    work, ctx, out = scenario()
    res = cmd_sessions_revert(ctx, "context turn 1")
    text = "\n".join(out)
    assert res.ok, res
    assert _read(work) == "changed", f"context 不得动文件：{_read(work)!r}"
    assert len(ctx.context.turns) == 0, "context 应截断对话视图"
    assert "未回滚" in text and "工作区保持现状" in text, text
    assert "上下文：回退" in text and "文件：**不回滚**" in text, text
    assert "工作区未改动" in text, text
    _sh.rmtree(work, ignore_errors=True)

    # ② files：对话不动 + 文件回滚 + 如实文案
    work, ctx, out = scenario()
    before = list(ctx.context.turns)
    res = cmd_sessions_revert(ctx, "files turn 1")
    text = "\n".join(out)
    assert res.ok, res
    assert _read(work) is None, "files 应回滚文件（回到会话起点=删除）"
    assert list(ctx.context.turns) == before, "files **不得改对话视图**"
    assert "对话未改动" in text and "已回滚文件" in text, text
    assert "上下文：保持现状" in text and "文件：恢复" in text, text
    assert "旧记忆" in text, text
    _sh.rmtree(work, ignore_errors=True)

    # ③ both（target 缺省 = 1）：两者都做 + 既有文案
    work, ctx, out = scenario()
    res = cmd_sessions_revert(ctx, "both turn 1")
    text = "\n".join(out)
    assert res.ok, res
    assert _read(work) is None, "both 应回滚文件"
    assert len(ctx.context.turns) == 0, "both 应截断对话"
    assert "文件已逐轮回滚" in text, text
    assert "上下文：回退" in text and "文件：恢复" in text, text
    assert "可撤销：执行后栈" in text, text
    _sh.rmtree(work, ignore_errors=True)

    # ④ 根 /sessions revert 无参 & status：只读，不执行回退；status 字段齐全
    work, ctx, out = scenario()
    turns_before = list(ctx.context.turns)
    res = cmd_sessions_revert(ctx, "")
    text = "\n".join(out)
    assert res.ok, res
    assert "回退栈" in text and "用法" in text, text
    assert list(ctx.session.checkpoint.get("revert_stack") or []) == [], \
        "根 /revert 不得压栈/回退"
    assert list(ctx.context.turns) == turns_before and _read(work) == "changed"
    out.clear()
    cmd_sessions_revert(ctx, "files turn 1")            # 造一条栈，供 status 只读显示
    stack_before = [dict(e) for e in ctx.session.checkpoint["revert_stack"]]
    turns_before = list(ctx.context.turns)
    out.clear()
    res = cmd_sessions_revert(ctx, "status")
    text = "\n".join(out)
    assert res.ok, res
    for needle in ("scope=", "target=", "files=", "messages=",
                   "undoable=", "下次撤销"):
        assert needle in text, (needle, text)
    assert ctx.session.checkpoint["revert_stack"] == stack_before, \
        "status 不得弹栈/改栈"
    assert list(ctx.context.turns) == turns_before, "status 不得改上下文"
    assert _read(work) is None, "status 不得改文件（沿用 files 回滚后的状态）"
    _sh.rmtree(work, ignore_errors=True)

    # ⑤ 旧旗标 / 裸数字（模式缺失）：可见 user_error，且什么都不做
    for arg, needle in (("--context-only 1", "未知回退子命令"),
                        ("--files-only 1", "未知回退子命令"),
                        ("1", "未知回退子命令")):
        work, ctx, out = scenario()
        before = list(ctx.context.turns)
        res = cmd_sessions_revert(ctx, arg)
        text = "\n".join(out)
        assert (res.status, res.exit_code) == ("user_error", 2), (arg, res)
        assert needle in text, f"{arg} 应可见报错：{text}"
        assert _read(work) == "changed", f"{arg} 不得动文件"
        assert list(ctx.context.turns) == before, f"{arg} 不得动对话"
        _sh.rmtree(work, ignore_errors=True)

    # ⑥ undo 无参 = 1（与 target 缺省一致；不静默改成别的次数）
    work, ctx, out = scenario()
    cmd_sessions_revert(ctx, "files turn 1")
    assert len(ctx.session.checkpoint.get("revert_stack") or []) == 1
    # files-only undo：不写 sys_branch、不清窗口、不 replay 上下文
    events_before = list(ctx.context.events)
    window_before = getattr(ctx.context, "context_window", None)
    render_calls: list = []
    ctx.render_history = lambda *a, **k: render_calls.append(a)
    out.clear()
    undone = cmd_sessions_revert(ctx, "undo")
    assert undone.ok, undone
    assert not (ctx.session.checkpoint.get("revert_stack") or []), \
        "无参 /sessions revert undo 应只撤销 1 次"
    assert any("已撤销 1 次回退" in t for t in out), out
    assert list(ctx.context.events) == events_before, \
        "files-only undo 不得写 sys_branch/任何事件"
    assert getattr(ctx.context, "context_window", None) is window_before, \
        "files-only undo 不得清/换 window"
    assert render_calls == [], "files-only undo 不得 replay 上下文"
    assert any("对话/窗口未改动" in t for t in out), out
    _sh.rmtree(work, ignore_errors=True)

    # ⑦ context undo：replay 必须在 return 前可达（死代码回归）
    work, ctx, out = scenario()
    cmd_sessions_revert(ctx, "context turn 1")
    out.clear()
    cmd_sessions_revert(ctx, "status")
    assert any("scope=context-only" in t and "messages=" in t
               and "messages=0" not in t for t in out), out
    render_calls = []
    ctx.render_history = lambda *a, **k: render_calls.append(a)
    out.clear()
    undone = cmd_sessions_revert(ctx, "undo")
    assert undone.ok, undone
    assert render_calls, "context undo 必须在 return 前 replay 历史（死代码回归）"
    _sh.rmtree(work, ignore_errors=True)

    # ⑧ undo 预览后确认；取消（含非交互默认 False）= 零文件/零上下文修改
    work, ctx, out = scenario()
    cmd_sessions_revert(ctx, "files turn 1")
    stack_before = [dict(e) for e in ctx.session.checkpoint["revert_stack"]]
    file_before = _read(work)                 # files 回滚后的工作区状态
    turns_before = list(ctx.context.turns)
    events_before = list(ctx.context.events)
    window_before = getattr(ctx.context, "context_window", None)
    out.clear()
    ctx._confirm_impl = lambda prompt, command, args: False
    cancelled = cmd_sessions_revert(ctx, "undo")
    text = "\n".join(out)
    assert cancelled.ok, cancelled
    assert "已取消撤销" in text, text
    assert ctx.session.checkpoint["revert_stack"] == stack_before, \
        "取消不得弹栈"
    assert _read(work) == file_before, "取消不得恢复文件"
    assert list(ctx.context.turns) == turns_before, "取消不得改上下文"
    assert list(ctx.context.events) == events_before, "取消不得写事件"
    assert getattr(ctx.context, "context_window", None) is window_before, \
        "取消不得清/换 window"
    _sh.rmtree(work, ignore_errors=True)

    work, ctx, out = scenario()
    cmd_sessions_revert(ctx, "context turn 1")
    stack_before = [dict(e) for e in ctx.session.checkpoint["revert_stack"]]
    turns_before = list(ctx.context.turns)
    events_before = list(ctx.context.events)
    out.clear()
    ctx._confirm_impl = lambda prompt, command, args: False
    cancelled = cmd_sessions_revert(ctx, "undo")
    text = "\n".join(out)
    assert cancelled.ok, cancelled
    assert "已取消撤销" in text, text
    assert ctx.session.checkpoint["revert_stack"] == stack_before
    assert list(ctx.context.turns) == turns_before
    assert list(ctx.context.events) == events_before
    assert _read(work) == "changed", "context undo 取消不得动文件"
    _sh.rmtree(work, ignore_errors=True)

    print("✅ /revert 层级（both/context/files/undo/status + 根无参只读 + "
          "旧 flag/裸数字 user_error + undo 无参=1 + files undo 不碰上下文 + "
          "undo 确认取消零修改）")


def test_revert_user_state_errors_and_undo_argument():
    """D3/D4：0 轮/目标不存在与 /sessions revert undo 非法参数 → user_error（exit2）。

    - 用户状态错误不得标 internal_error（否则 --exec batch 被中止）；
    - undo 非数字/负数/0 必须报错，不得静默降级为 1。
    """
    from deeparche.product.orch.actions.revert import cmd_sessions_revert
    work = tempfile.mkdtemp(prefix="revert_err_")
    try:
        ctx = make_ctx(work)
        out: list[str] = []
        ctx.emit = lambda t, l="info": out.append(t)
        for arg in ("both turn 1", "both turn 0", "both turn 15",
                    "context turn 0", "files turn 0"):
            result = cmd_sessions_revert(ctx, arg)
            assert (result.status, result.exit_code) == ("user_error", 2), (
                arg, result)
            assert any("轮" in t for t in out), out
            out.clear()
        for arg in ("undo abc", "undo -1", "undo 0", "undo 1.5"):
            result = cmd_sessions_revert(ctx, arg)
            assert (result.status, result.code, result.exit_code) == (
                "user_error", "invalid_argument", 2), (arg, result)
            out.clear()
        # 无参仍合法（默认 1 的落地行为由 test_revert_hierarchy_modes ⑥ 验证）
        assert cmd_sessions_revert(ctx, "undo").ok
    finally:
        shutil.rmtree(work, ignore_errors=True)
    print("✅ /sessions revert turn 0轮/超范围 + undo 非数字/负数/0："
          "user_error(exit2)")


def _seed_store_session(store, sid, checkpoint):
    from deeparche.core.types import Part
    from deeparche.orch.event_journal import EventJournal
    from deeparche.tests.support.context_fixture import prompt_spec_dict

    ctx = ContextManager("SYS")
    journal = EventJournal(store.sessions_dir, sid)
    ctx.attach_event_journal(journal)
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("hello")
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="world")]))
    ctx.flush_event_journal()
    journal.close()
    store.save_index(
        sid, system_prompt="SYS", system_spec=prompt_spec_dict("SYS"),
        cost_data={}, checkpoint=dict(checkpoint), message_count=2,
        count_is_estimate=False)


def test_sessions_resume_view_required_no_id_first():
    """/sessions resume：无参/ id-first / 互斥旗标 ⇒ 用法错误且不恢复。"""
    from deeparche.core.command_grammar import CommandResult
    import deeparche.product.orch.actions.agent as agent_mod
    from deeparche.product.orch.actions import cmd_sessions

    work = tempfile.mkdtemp(prefix="sessions_view_")
    old = os.getcwd()
    os.chdir(work)
    try:
        ctx = make_ctx(work)
        ctx.work_dir = work
        ctx.session_mgr = FakeMgr()
        _seed_store_session(
            ctx.session_mgr._store, "sub-1",
            {"agent_type": "subagent", "parent": "p", "root": "p",
             "lineage": ["p"], "agent": "x"})
        calls: list[str] = []
        orig = agent_mod.cmd_resume
        agent_mod.cmd_resume = (
            lambda _ctx, sid: calls.append(sid) or CommandResult.ok_result())
        try:
            for arg in ("resume", "resume sub-1",
                        "resume subagent sub-1 --detach --promote"):
                result = cmd_sessions(ctx, arg)
                assert result.ok is False, (arg, result)
                assert not calls, (arg, calls)
        finally:
            agent_mod.cmd_resume = orig
        print("✅ /sessions resume 视图必填（无参/id-first/互斥旗标拒绝）")
    finally:
        os.chdir(old)
        shutil.rmtree(work, ignore_errors=True)


def test_sessions_detach_promote_show_semantics():
    """detach 只断链 / promote = primary 根（清 ownership）/ show 只读。"""
    from deeparche.core.command_grammar import CommandResult
    import deeparche.product.orch.actions.agent as agent_mod
    from deeparche.product.orch.actions import cmd_sessions

    work = tempfile.mkdtemp(prefix="sessions_detach_")
    old = os.getcwd()
    os.chdir(work)
    try:
        ctx = make_ctx(work)
        ctx.work_dir = work
        ctx.session_mgr = FakeMgr()
        store = ctx.session_mgr._store
        _seed_store_session(
            store, "sub-1",
            {"agent_type": "subagent", "parent": "p", "root": "p",
             "lineage": ["p"], "agent": "x", "status": "ok"})
        _seed_store_session(
            store, "sub-2",
            {"agent_type": "subagent", "parent": "p", "root": "p",
             "lineage": ["p"], "agent": "x", "status": "ok"})
        _seed_store_session(
            store, "main-1", {"agent": "code", "revert_stack": []})
        calls: list[str] = []
        orig = agent_mod.cmd_resume
        agent_mod.cmd_resume = (
            lambda _ctx, sid: calls.append(sid) or CommandResult.ok_result())
        try:
            # 活跃目标被另一运行实例 owner 持有：--detach 也不得绕过租约
            holder = store.acquire_writer("sub-1", "detach-holder-owner")
            try:
                result_busy = cmd_sessions(
                    ctx, "resume subagent sub-1 --detach")
                assert result_busy.ok is False and \
                    result_busy.code == "session_busy", result_busy
                assert not calls, "--detach busy 不得调用 cmd_resume"
            finally:
                store.release_writer("sub-1", "detach-holder-owner")
            result = cmd_sessions(ctx, "resume subagent sub-1 --detach")
            assert result.ok, result
            cp1 = json.loads(
                (store.sessions_dir / "sub-1" / "session.json")
                .read_text(encoding="utf-8"))["checkpoint"]
            assert cp1.get("agent_type") == "subagent", cp1
            assert "parent" not in cp1 and "root" not in cp1 \
                and "lineage" not in cp1, cp1
            assert cp1.get("agent") == "x", cp1

            result = cmd_sessions(ctx, "resume subagent sub-2 --promote")
            assert result.ok, result
            cp2 = json.loads(
                (store.sessions_dir / "sub-2" / "session.json")
                .read_text(encoding="utf-8"))["checkpoint"]
            assert cp2.get("agent_type") == "primary", cp2
            assert "parent" not in cp2 and "root" not in cp2 \
                and "lineage" not in cp2, cp2
            assert cp2.get("agent") == "x", cp2

            # 视图一致性：promote 后进入 main 视图、退出 subagent 视图；
            # detach 后仍是 subagent 视图。show 显示的 identity/parent/root
            # 必须与 checkpoint 一致。
            feedback: list[str] = []
            real_emit = ctx.emit
            ctx.emit = lambda t, l="info": feedback.append(str(t))
            try:
                cmd_sessions(ctx, "list main --ids")
                main_ids = list(feedback)
                feedback.clear()
                cmd_sessions(ctx, "list subagent --ids")
                sub_ids = list(feedback)
                feedback.clear()
                assert cmd_sessions(ctx, "show sub-2 --limit 1").ok
                show_promoted = "\n".join(feedback)
                feedback.clear()
                assert cmd_sessions(ctx, "show sub-1 --limit 1").ok
                show_detached = "\n".join(feedback)
            finally:
                ctx.emit = real_emit
            assert "sub-2" in main_ids and "sub-2" not in sub_ids, (
                main_ids, sub_ids)
            assert "sub-1" not in main_ids and "sub-1" in sub_ids, (
                main_ids, sub_ids)
            assert "身份: primary" in show_promoted, show_promoted
            assert "parent: -" in show_promoted, show_promoted
            assert "root: -" in show_promoted, show_promoted
            assert "depth: 0" in show_promoted, show_promoted
            assert "身份: subagent" in show_detached, show_detached
            assert "parent: -" in show_detached, show_detached
            assert "root: -" in show_detached, show_detached

            calls_before = list(calls)
            result = cmd_sessions(ctx, "resume subagent main-1")
            assert result.ok is False, result
            assert calls == calls_before, "类型不匹配不得恢复"

            before_sid = ctx.current_session_id
            before_cp = json.loads(
                (store.sessions_dir / "sub-1" / "session.json")
                .read_text(encoding="utf-8"))["checkpoint"]
            result = cmd_sessions(ctx, "show sub-1 --limit 1")
            assert result.ok, result
            assert ctx.current_session_id == before_sid, "show 不得切换会话"
            after_cp = json.loads(
                (store.sessions_dir / "sub-1" / "session.json")
                .read_text(encoding="utf-8"))["checkpoint"]
            assert after_cp == before_cp, "show 不得改身份/元数据"
        finally:
            agent_mod.cmd_resume = orig
        print("✅ /sessions detach 只断链 / promote = primary 根 / show 只读 / "
              "list 视图一致")
    finally:
        os.chdir(old)
        shutil.rmtree(work, ignore_errors=True)


def test_sessions_count_single_source_and_empty_state():
    """A1：list/show 头部/footer 同为对话 turn；无 turn 空态；show 只读。"""
    from deeparche.core.types import Part
    from deeparche.orch.event_journal import EventJournal
    from deeparche.orch.transcript import DisplayProjector, conversation_count
    from deeparche.product.orch.actions import cmd_sessions
    from deeparche.tests.support.context_fixture import prompt_spec_dict

    def _seed(store, sid, build, checkpoint):
        ctx = ContextManager("SYS")
        journal = EventJournal(store.sessions_dir, sid)
        ctx.attach_event_journal(journal)
        ctx.ensure_epoch("SYS", [])
        build(ctx)
        ctx.flush_event_journal()
        journal.close()
        count = conversation_count(DisplayProjector.project(ctx.events))
        store.save_index(
            sid, system_prompt="SYS", system_spec=prompt_spec_dict("SYS"),
            cost_data={}, checkpoint=dict(checkpoint), message_count=count,
            count_is_estimate=False)

    def _dialogue(ctx):
        for i in range(11):
            ctx.add_user(f"q{i}")
            ctx.add_assistant(Turn(
                role="assistant", parts=[Part(type="text", text=f"a{i}")]))
        ctx.append_control("sys_command", {
            "direction": "input", "text": "/x", "call_id": "c1"},
            critical=True)
        ctx.inject("notice", kind="mcp")

    def _controls_only(ctx):
        ctx.append_control("sys_command", {
            "direction": "input", "text": "/x", "call_id": "c1"},
            critical=True)
        ctx.append_control("sys_command", {
            "direction": "output", "text": "ok", "call_id": "c2"},
            critical=True)
        ctx.inject("notice", kind="mcp")

    work = tempfile.mkdtemp(prefix="sessions_count_")
    old = os.getcwd()
    os.chdir(work)
    try:
        ctx = make_ctx(work)
        ctx.work_dir = work
        ctx.session_mgr = FakeMgr()
        store = ctx.session_mgr._store
        _seed(store, "mix-1", _dialogue, {"agent": "code"})
        _seed(store, "cmd-1", _controls_only, {"agent": "code"})
        # 24 条可见记录（22 对话 turn + 1 命令 + 1 通知）——不得冒充消息数。
        mix_dir = store.sessions_dir / "mix-1"

        feedback: list[str] = []
        real_emit = ctx.emit
        ctx.emit = lambda t, l="info": feedback.append(str(t))
        try:
            cmd_sessions(ctx, "list main")
            list_text = "\n".join(feedback)
            feedback.clear()
            assert "mix-1" in list_text and "22 msgs" in list_text, list_text
            assert "cmd-1" in list_text and "0 msgs" in list_text, list_text
            assert "24 msgs" not in list_text, list_text

            assert cmd_sessions(ctx, "show mix-1").ok
            show_text = "\n".join(feedback)
            feedback.clear()
            assert "消息数: 22" in show_text, show_text
            # 默认 8 MiB 页预算：22 条对话同页返回；无截断 footer。
            assert "共 22 条" not in show_text, show_text
            assert "/x" not in show_text, "控制记录不得混入对话显示"
            assert "[user] q0" in show_text, show_text
            assert "[user] q10" in show_text, show_text

            assert cmd_sessions(ctx, "show cmd-1").ok
            empty_text = "\n".join(feedback)
            feedback.clear()
            assert "消息数: 0" in empty_text, empty_text
            assert "无对话 turn" in empty_text, empty_text
            assert "[user]" not in empty_text, empty_text

            result = cmd_sessions(ctx, "show mix-1 --limit 0")
            assert result.ok is False, result
            assert "正整数" in "\n".join(feedback), feedback
            feedback.clear()
            result = cmd_sessions(ctx, "show mix-1 --limit 1001")
            assert result.ok is False, result
            assert feedback, "超上限 limit 必须 fail-visible"
            feedback.clear()

            # show 只读：索引/事件字节不变（含 --limit 路径）。
            idx_before = (mix_dir / "session.json").read_bytes()
            ev_before = (mix_dir / "events.jsonl").read_bytes()
            assert cmd_sessions(ctx, "show mix-1 --limit 1").ok
            assert (mix_dir / "session.json").read_bytes() == idx_before, \
                "show 不得改索引"
            assert (mix_dir / "events.jsonl").read_bytes() == ev_before, \
                "show 不得改事件"
        finally:
            ctx.emit = real_emit
        print("✅ A1：list/show 头部/footer 同口径 = 对话 turn；"
              "无 turn 空态；show 只读")
    finally:
        os.chdir(old)
        shutil.rmtree(work, ignore_errors=True)


def test_sessions_list_views_default_main():
    """/sessions list：默认 main；视图过滤 + limit/tree/flat。"""
    from deeparche.product.orch.actions import cmd_sessions

    work = tempfile.mkdtemp(prefix="sessions_list_")
    old = os.getcwd()
    os.chdir(work)
    try:
        ctx = make_ctx(work)
        ctx.work_dir = work
        ctx.session_mgr = FakeMgr()
        store = ctx.session_mgr._store
        _seed_store_session(store, "main-1", {"agent": "code"})
        _seed_store_session(
            store, "sub-1",
            {"agent_type": "subagent", "parent": "main-1",
             "root": "main-1", "lineage": ["main-1"], "agent": "code"})
        _seed_store_session(
            store, "sub-2",
            {"agent_type": "subagent", "parent": "main-1", "depth": 2,
             "root": "main-1", "lineage": ["main-1", "sub-1"],
             "agent": "code"})
        feedback: list[str] = []
        ctx.emit = lambda t, l="info": feedback.append(str(t))
        cmd_sessions(ctx, "list --ids")
        assert feedback == ["main-1"], feedback
        feedback.clear()
        cmd_sessions(ctx, "list subagent --ids")
        assert set(feedback) == {"sub-1", "sub-2"}, feedback
        feedback.clear()
        assert cmd_sessions(ctx, "list all --ids --limit 2").ok
        id_lines = [x for x in feedback if not x.strip().startswith("还有更多")]
        hint = next(
            (x for x in feedback if "--cursor " in x), "")
        assert len(id_lines) == 2 and len(set(id_lines)) == 2, feedback
        assert hint, feedback
        cursor = hint.split("--cursor ", 1)[1].strip().split()[0]
        feedback.clear()
        assert cmd_sessions(
            ctx, f"list all --ids --limit 2 --cursor {cursor}").ok
        second_ids = [x for x in feedback if not x.strip().startswith("还有更多")]
        assert len(second_ids) == 1, feedback
        assert set(id_lines + second_ids) == {"main-1", "sub-1", "sub-2"}
        assert not any("还有更多" in x for x in feedback), feedback
        feedback.clear()
        assert cmd_sessions(ctx, "list all --ids --limit 0").ok is False
        assert cmd_sessions(ctx, "list all --ids --limit 501").ok is False
        assert cmd_sessions(ctx, "list all --ids --cursor bad").ok is False
        assert cmd_sessions(ctx, "list all --ids --cursor").ok is False
        feedback.clear()
        assert cmd_sessions(ctx, "list all --tree").ok
        assert cmd_sessions(ctx, "list all --flat").ok
        assert cmd_sessions(ctx, "list --tree --flat").ok is False
        print("✅ /sessions list 默认 main + 视图/limit/cursor/tree/flat")
    finally:
        os.chdir(old)
        shutil.rmtree(work, ignore_errors=True)


def test_resume_child_root_binds_manager_without_promote():
    """子会话恢复：manager 绑定新会话为根，且 checkpoint kind 不变。"""
    from deeparche.product.orch.actions import cmd_resume
    from deeparche.tests.support.context_fixture import (
        context_from_messages, prompt_spec_dict)

    work = tempfile.mkdtemp(prefix="resume_child_root_")
    old = os.getcwd()
    os.chdir(work)
    try:
        ctx = make_ctx(work)
        hist = [{"role": "user", "content": "hi"},
                {"role": "assistant", "content": "hello"}]
        hc = context_from_messages("sys-msg", hist)
        ctx.session_mgr = FakeMgr(sessions={
            "sub-child": {
                "system_prompt": "sys-msg",
                "system_spec": prompt_spec_dict("sys-msg"),
                "messages": hist,
                "cost_data": {},
                "events": [e.to_dict() for e in hc.events],
                "checkpoint": {"agent_type": "subagent", "parent": "p",
                               "root": "p", "agent": "plan"},
            },
        })

        # 阶段1：无 set_parent_session_id/rebind 补丁——动态上下文 getter
        # 从当前会话/组件读取；恢复不再向 manager 打补丁。
        mgr = object()
        ctx.subagent_mgr = mgr
        result = cmd_resume(ctx, "sub-child")
        assert result.ok, result
        assert ctx.current_session_id == "sub-child"
        assert not hasattr(mgr, "rebind") and not hasattr(mgr, "set_parent_session_id")
        print("✅ 子会话统一恢复（无 manager 重绑补丁；无静默 promote）")
    finally:
        os.chdir(old)
        shutil.rmtree(work, ignore_errors=True)


def test_revert_no_file_change_messages():
    """F1：`/revert files` 文案必须与文件回滚实况一致。

    判据：
    - files-only 无文件 ⇒ “文件：无变更”；对话/事件不变，不压栈（无空 undo 条目）；
    - files-only 有文件但目标点无 hash ⇒ confirm 前 user_error(exit2)，
      不压栈、不动文件/对话/事件，不得显示“恢复 N 个”；
    - 命名检查点同样适用；
    - both / context-only 无文件 ⇒ 既有“只回退对话”文案不变。
    """
    import shutil as _sh
    if _sh.which("git") is None:
        print("  [跳过] git 不可用")
        return
    from deeparche.product.orch.actions.revert import cmd_sessions_revert
    from deeparche.product.orch.revert import (
        begin_turn_snapshot, record_turn_snapshot,
    )
    from deeparche.core.types import Part, Turn
    from deeparche.orch.transcript import DisplayProjector, turn_dicts

    def scenario():
        work = tempfile.mkdtemp(prefix="revnofile_")
        ctx = make_ctx(work, confirm_result=True, with_snapshot=True)
        base = ctx.components.checkpoint.baseline()
        ctx.context.add_user("任务")
        ctx.context.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text="ok")]))
        ctx.messages_log = turn_dicts(
            DisplayProjector.project(ctx.context.events))
        ctx.session.checkpoint = {"baseline": base}
        begin_turn_snapshot(ctx.session.checkpoint, ctx.components,
                            ctx.context.events[-1].seq)
        record_turn_snapshot(ctx.session.checkpoint, ctx.components,
                             ctx.context.events[-1].seq)
        out: list[str] = []
        ctx.emit = lambda t, l="info": out.append(t)
        return work, ctx, out

    dialogue_only = "无文件变更，只回退对话（/sessions revert undo 可恢复）"

    # ① files-only 无文件：准确文案 + 状态/上下文不变 + 不生成空 undo 条目
    work, ctx, out = scenario()
    turns_before = list(ctx.context.turns)
    events_before = list(ctx.context.events)
    confirm_calls: list = []
    ctx._confirm_impl = lambda *a: (confirm_calls.append(a), True)[1]
    res = cmd_sessions_revert(ctx, "files turn 1")
    text = "\n".join(out)
    assert res.ok, res
    assert "文件：无变更" in text, text
    assert "无文件变更，上下文保持现状" in text, text
    assert "只回退对话" not in text, text
    assert "已回滚文件" not in text, text
    assert confirm_calls == [], "无文件可回滚时不应进入确认"
    assert not (ctx.session.checkpoint.get("revert_stack") or []), \
        "无文件可回滚不得生成空 undo 条目"
    assert list(ctx.context.turns) == turns_before, "files-only 不得改对话"
    assert list(ctx.context.events) == events_before, "files-only 不得写事件"
    out.clear()
    res = cmd_sessions_revert(ctx, "status")
    status = "\n".join(out)
    assert res.ok, res
    assert "回退栈：空" in status, status
    assert list(ctx.context.turns) == turns_before, "status 不得改对话"
    _sh.rmtree(work, ignore_errors=True)

    # ② files-only 命名检查点无文件：覆盖命名检查点空文件分支
    work, ctx, out = scenario()
    repo = ctx.components.checkpoint
    _visible = [r for r in DisplayProjector.project(ctx.context.events)
                if r.visible]
    turns_before = list(ctx.context.turns)
    ctx.session.checkpoint["points"] = [{
        "label": "cp-empty",
        "hash": repo.checkpoint("cp-empty"),
        "seq": int(ctx.context.events[-1].seq),
        "event_id": _visible[-1].event_id,
    }]
    confirm_calls = []
    ctx._confirm_impl = lambda *a: (confirm_calls.append(a), True)[1]
    res = cmd_sessions_revert(ctx, "files checkpoint cp-empty")
    text = "\n".join(out)
    assert res.ok, res
    assert "文件：无变更" in text, text
    assert "只回退对话" not in text, text
    assert "已回滚文件" not in text, text
    assert confirm_calls == [], "无文件可回滚时不应进入确认"
    assert not (ctx.session.checkpoint.get("revert_stack") or []), \
        "命名检查点无文件也不得生成空 undo 条目"
    assert list(ctx.context.turns) == turns_before, "files-only 不得改对话"
    _sh.rmtree(work, ignore_errors=True)

    # ③ files-only 命名检查点无 hash：confirm 前 user_error，零副作用
    work, ctx, out = scenario()
    user_ev = next(ev for ev in ctx.context.events
                   if ev.kind == "turn"
                   and str((ev.payload.get("turn") or {}).get("role")) == "user")
    turns_before = list(ctx.context.turns)
    events_before = list(ctx.context.events)
    ctx.session.checkpoint["baseline"] = ""
    ctx.session.checkpoint["turns"] = [{
        "seq": int(ctx.context.events[-1].seq),
        "hash": "",
        "files": ["nohash.txt"],
    }]
    ctx.session.checkpoint["points"] = [{
        "label": "cp-nohash",
        "hash": "",
        "seq": int(user_ev.seq),
        "event_id": user_ev.event_id,
    }]
    confirm_calls = []
    ctx._confirm_impl = lambda *a: (confirm_calls.append(a), True)[1]
    res = cmd_sessions_revert(ctx, "files checkpoint cp-nohash")
    text = "\n".join(out)
    assert (res.status, res.exit_code) == ("user_error", 2), res
    assert "文件：无法回滚（目标点无可用文件快照）" in text, text
    assert "恢复 1 个" not in text, "no-hash 预览不得显示“恢复 N 个”"
    assert "已回滚文件" not in text, text
    assert confirm_calls == [], "no-hash 必须在 confirm 前 user_error"
    assert not (ctx.session.checkpoint.get("revert_stack") or []), \
        "no-hash 不得压栈/生成空 undo 条目"
    assert list(ctx.context.turns) == turns_before, "files-only 不得改对话"
    assert list(ctx.context.events) == events_before, "files-only 不得写事件"
    _sh.rmtree(work, ignore_errors=True)

    # ④ both 无文件：既有文案不变；对话确实回退
    work, ctx, out = scenario()
    res = cmd_sessions_revert(ctx, "both turn 1")
    text = "\n".join(out)
    assert res.ok, res
    assert dialogue_only in text, text
    assert len(ctx.context.turns) == 0, "both 应回退对话"
    _sh.rmtree(work, ignore_errors=True)

    # ⑤ context-only 无文件：既有文案不变
    work, ctx, out = scenario()
    res = cmd_sessions_revert(ctx, "context turn 1")
    text = "\n".join(out)
    assert res.ok, res
    assert dialogue_only in text, text
    assert len(ctx.context.turns) == 0, "context 应回退对话"
    _sh.rmtree(work, ignore_errors=True)

    # ⑥ files-only 无快照仓库（turns 路径）：confirm 前 user_error，零副作用
    work = tempfile.mkdtemp(prefix="revnofile_nosnap_")
    ctx = make_ctx(work, confirm_result=True, with_snapshot=False)
    ctx.context.add_user("任务")
    ctx.context.add_assistant(Turn(role="assistant", parts=[
        Part(type="tool_call", tool_call_id="c1", tool_name="write",
             tool_arguments={"path": "out1.txt", "content": "v1"})]))
    ctx.context.add_tool_result("c1", "write", "ok")
    with open(os.path.join(work, "out1.txt"), "w", encoding="utf-8") as f:
        f.write("keep")
    out = []
    ctx.emit = lambda t, l="info": out.append(t)
    turns_before = list(ctx.context.turns)
    events_before = list(ctx.context.events)
    confirm_calls = []
    ctx._confirm_impl = lambda *a: (confirm_calls.append(a), True)[1]
    res = cmd_sessions_revert(ctx, "files turn 1")
    text = "\n".join(out)
    assert (res.status, res.exit_code) == ("user_error", 2), res
    assert "文件：无法回滚（目标点无可用文件快照）" in text, text
    assert "恢复 1 个" not in text, "no-hash 预览不得显示“恢复 N 个”"
    assert "已回滚文件" not in text, text
    assert confirm_calls == [], "no-hash 必须在 confirm 前 user_error"
    assert not (ctx.session.checkpoint.get("revert_stack") or []), \
        "no-hash 不得压栈/生成空 undo 条目"
    assert list(ctx.context.turns) == turns_before, "files-only 不得改对话"
    assert list(ctx.context.events) == events_before, "files-only 不得写事件"
    with open(os.path.join(work, "out1.txt"), encoding="utf-8") as f:
        assert f.read() == "keep", "files-only no-hash 不得改工作区"
    _sh.rmtree(work, ignore_errors=True)

    print("✅ /revert files 文案：无文件/无快照准确；"
          "no-hash confirm 前 user_error；both/context 文案不变")


def test_revert_no_hash_preflight_and_both_context_semantics():
    """RES-103/F1：no-hash 能力前置 + both/context 语义不变 + 栈无空条目。

    判据：
    - files-only 无 hash（即使 repo 可用）：confirm 前 user_error，零副作用、不压栈；
    - both 无 hash：预览明确“无法恢复 N 个（目标点无可用文件快照）——仅回退
      上下文”；上下文仍回退，文件不动；栈条目有 messages（非空），undo 只回上下文；
    - context-only 无 hash：文件不回滚（既有语义）；上下文回退；undo 只回上下文；
    - files-only 有 hash：预览“恢复 N 个”，执行恢复文件并压栈（hash/files 齐全），
      undo 恢复文件并弹栈——栈中无空条目。
    """
    import shutil as _sh
    if _sh.which("git") is None:
        print("  [跳过] git 不可用")
        return
    from deeparche.product.orch.actions.revert import cmd_sessions_revert
    from deeparche.product.orch.revert import (
        begin_turn_snapshot, record_turn_snapshot,
    )
    from deeparche.core.types import Part, Turn
    from deeparche.orch.transcript import DisplayProjector, turn_dicts

    def scenario(with_snapshot: bool):
        work = tempfile.mkdtemp(prefix="revnohash_")
        ctx = make_ctx(work, confirm_result=True, with_snapshot=with_snapshot)
        ctx.context.add_user("任务")
        ctx.context.add_assistant(Turn(role="assistant", parts=[
            Part(type="tool_call", tool_call_id="c1", tool_name="write",
                 tool_arguments={"path": "out1.txt", "content": "v1"})]))
        ctx.context.add_tool_result("c1", "write", "ok")
        ctx.messages_log = turn_dicts(
            DisplayProjector.project(ctx.context.events))
        out: list[str] = []
        ctx.emit = lambda t, l="info": out.append(t)
        return work, ctx, out

    def write(work, content):
        with open(os.path.join(work, "out1.txt"), "w", encoding="utf-8") as f:
            f.write(content)

    def read(work):
        with open(os.path.join(work, "out1.txt"), encoding="utf-8") as f:
            return f.read()

    # ① both 无 hash：文件不可恢复警告 + 上下文仍回退；undo 只回上下文
    work, ctx, out = scenario(with_snapshot=False)
    write(work, "keep")
    res = cmd_sessions_revert(ctx, "both turn 1")
    text = "\n".join(out)
    assert res.ok, res
    assert "文件：无变更" in text, text
    assert "上下文：回退" in text, text
    assert "只回退对话" in text, text
    assert "已回滚文件" not in text, text
    assert read(work) == "keep", "both no-hash 不得改文件"
    assert len(ctx.context.turns) == 0, "both 仍应回退上下文"
    stack = ctx.session.checkpoint.get("revert_stack") or []
    assert len(stack) == 1, stack
    entry = stack[0]
    assert entry["hash"] is None and entry["files"] == [], entry
    assert entry["messages"] > 0, "both 条目有对话回退 ⇒ 不是空 undo 条目"
    out.clear()
    undone = cmd_sessions_revert(ctx, "undo")
    assert undone.ok, undone
    assert len(ctx.context.turns) == 3, "undo 应恢复上下文"
    assert read(work) == "keep", "both no-hash undo 不得改文件"
    assert not (ctx.session.checkpoint.get("revert_stack") or []), "undo 应弹栈"
    _sh.rmtree(work, ignore_errors=True)

    # ② context-only 无 hash：文件不回滚（既有语义）；上下文回退；undo 只回上下文
    work, ctx, out = scenario(with_snapshot=False)
    write(work, "keep")
    res = cmd_sessions_revert(ctx, "context turn 1")
    text = "\n".join(out)
    assert res.ok, res
    assert "文件：无变更（工作区保持现状）" in text, text
    assert read(work) == "keep", "context-only 不得改文件"
    assert len(ctx.context.turns) == 0, "context-only 应回退上下文"
    stack = ctx.session.checkpoint.get("revert_stack") or []
    assert len(stack) == 1, stack
    assert stack[0]["hash"] is None, "context-only 不产生文件快照 hash"
    assert stack[0]["messages"] > 0, "context-only 条目有对话回退"
    out.clear()
    undone = cmd_sessions_revert(ctx, "undo")
    assert undone.ok, undone
    assert len(ctx.context.turns) == 3, "undo 应恢复上下文"
    assert read(work) == "keep", "context-only undo 不得改文件"
    assert not (ctx.session.checkpoint.get("revert_stack") or []), "undo 应弹栈"
    _sh.rmtree(work, ignore_errors=True)

    # ③ files-only 无 hash（repo 可用但目标点无可用快照）：前置失败，零副作用
    work, ctx, out = scenario(with_snapshot=True)
    ctx.session.checkpoint = {
        "baseline": "",
        "turns": [{"seq": int(ctx.context.events[-1].seq), "hash": "",
                   "files": ["out1.txt"]}],
    }
    write(work, "keep")
    turns_before = list(ctx.context.turns)
    events_before = list(ctx.context.events)
    confirm_calls = []
    ctx._confirm_impl = lambda *a: (confirm_calls.append(a), True)[1]
    res = cmd_sessions_revert(ctx, "files turn 1")
    text = "\n".join(out)
    assert (res.status, res.exit_code) == ("user_error", 2), res
    assert "文件：无法回滚（目标点无可用文件快照）" in text, text
    assert "恢复 1 个" not in text, "no-hash 预览不得显示“恢复 N 个”"
    assert confirm_calls == [], "no-hash 必须在 confirm 前 user_error"
    assert not (ctx.session.checkpoint.get("revert_stack") or []), \
        "no-hash 不得压栈/生成空 undo 条目"
    assert list(ctx.context.turns) == turns_before, "files-only 不得改对话"
    assert list(ctx.context.events) == events_before, "files-only 不得写事件"
    assert read(work) == "keep", "files-only no-hash 不得改工作区"
    _sh.rmtree(work, ignore_errors=True)

    # ④ files-only 有 hash：预览/执行/undo 栈一致，无空条目
    work, ctx, out = scenario(with_snapshot=True)
    repo = ctx.components.checkpoint
    ctx.session.checkpoint = {"baseline": repo.baseline()}
    begin_turn_snapshot(ctx.session.checkpoint, ctx.components,
                        ctx.context.events[-1].seq)
    write(work, "v1")
    record_turn_snapshot(ctx.session.checkpoint, ctx.components,
                         ctx.context.events[-1].seq)
    write(work, "changed")
    confirm_calls = []
    ctx._confirm_impl = lambda *a: (confirm_calls.append(a), True)[1]
    res = cmd_sessions_revert(ctx, "files turn 1")
    text = "\n".join(out)
    assert res.ok, res
    assert "文件：恢复 1 个" in text, text
    assert "文件已逐轮回滚" in text, text
    assert confirm_calls, "有 hash 的正常路径应进入确认"
    assert not os.path.exists(os.path.join(work, "out1.txt")), \
        "files-only 有 hash 应恢复文件"
    stack = ctx.session.checkpoint.get("revert_stack") or []
    assert len(stack) == 1, stack
    entry = stack[0]
    assert entry["hash"] and entry["files"] == ["out1.txt"], entry
    assert entry["messages"] == 0, "files-only 条目不改上下文"
    out.clear()
    undone = cmd_sessions_revert(ctx, "undo")
    assert undone.ok, undone
    assert read(work) == "changed", "undo 应恢复到 pre-revert 状态"
    assert not (ctx.session.checkpoint.get("revert_stack") or []), "undo 应弹栈"
    _sh.rmtree(work, ignore_errors=True)

    print("✅ /revert no-hash：files-only 前置失败；both/context 语义不变；"
          "栈无空条目；undo 恢复一致")


if __name__ == "__main__":
    tests = [
        test_agent_new_removed_no_write_path,
        test_checkpoint_real_git,
        test_resume_rebuild,
        test_agent_switch_gated,
        test_agent_catalog_command_boundary,
        test_agent_switch_sampling_override_no_model,
        test_diff_uses_snapshot_repo,
        test_prompt_coverage_level_reversed,
        test_agent_hooks_config_switch,
        test_new_command,
        test_new_empty_session_resume_with_spec,
        test_new_full_agent_tool_assembly_without_hot_reload,
        test_fork_keeps_compaction_policy,
        test_resume_current_session_last,
        test_name_preserves_session_fields,
        test_sessions_rename_requires_exact_id,
        test_sessions_delete_requires_exact_id,
        test_resume_requires_exact_id,
        test_name_no_arg_keeps_current_view,
        test_skills_command_subcommands,
        test_revert_hierarchy_modes,
        test_revert_no_file_change_messages,
        test_revert_no_hash_preflight_and_both_context_semantics,
        test_revert_user_state_errors_and_undo_argument,
        test_provider_switch_re_resolves_model_params,
        test_provider_switch_keeps_explicit_thinking_effort,
        test_persistent_crud,
        test_persistent_id_stable_across_resume,
        test_resume_rejects_missing_spec_sessions,
        test_sessions_resume_view_required_no_id_first,
        test_sessions_detach_promote_show_semantics,
        test_sessions_count_single_source_and_empty_state,
        test_sessions_list_views_default_main,
        test_resume_child_root_binds_manager_without_promote,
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
        print(f"\n命令副作用测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n命令副作用测试全部通过 ✅（{len(tests)} 项）")
