#!/usr/bin/env python3
"""阶段4（OUT-000872）：清理/0 兼容/架构边界/提示词缓解/tag+add 验收测试。"""

import ast
import json
import sys
import tempfile
from pathlib import Path
from types import SimpleNamespace

code_dir = Path(__file__).parent.parent.parent
repo_dir = code_dir.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402,F401

from deeparche.builtin.subagent_tool import register_subagent_tool  # noqa: E402
from deeparche.builtin.registry import BUILTIN_PACKAGE_BY_NAME  # noqa: E402
from deeparche.core.tools import ToolRegistry  # noqa: E402
from deeparche.orch.subagent import (  # noqa: E402
    SubAgentConfig, SubAgentDeps, SubAgentManager, SubAgentPolicy,
)
from deeparche.orch.subagent_config import parse_subagent_policy  # noqa: E402
from deeparche.product.orch.actions.session import cmd_sessions  # noqa: E402
from deeparche.product.orch.app import register_subagent_tool as _prod_reg  # noqa: E402
from deeparche.product.orch.paths import sessions_dir  # noqa: E402
from deeparche.product.orch.session_store import make_session_store  # noqa: E402
from deeparche.tests.support.context_fixture import write_event_session  # noqa: E402
from deeparche.tests.test_commands_side_effects import make_ctx  # noqa: E402


_TOOL_NAMES = {
    "subagent", "subagent_list", "subagent_status", "subagent_session",
    "subagent_wait", "subagent_steer", "subagent_cancel",
    "subagent_cancel_all", "subagent_update", "subagent_remove",
    "subagent_delete",
}


class _MinManager:
    allow_model_change = False
    inject_messages = None

    def list_types(self):
        return ["all"]


def _prod_mgr(work, store, sid):
    tools = ToolRegistry()
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.tests.support.subagent_fixture import with_assembler
    loop = AgentLoop(llm=None, context=ContextManager("sys"), tools=tools)
    deps = with_assembler(
        parent_loop=loop, parent_registry=tools, session_mgr=store,
        parent_session_id=sid, session_id=sid, work_dir=str(work),
        providers={}, toml_config={}, cost_presets={})
    mgr = SubAgentManager(
        deps, SubAgentPolicy(configs={
            "all": SubAgentConfig(name="all", description="全")}))
    reg = ToolRegistry()
    _prod_reg(reg, mgr, providers={}, toml_config={}, cost_presets={},
              work_dir=str(work))
    return mgr, reg, getattr(mgr, "_product_subagent_backend", None)


def _emit_ctx():
    out: list[tuple[str, str]] = []
    ctx = type("_Ctx", (), {
        "emit": lambda self, text, level="info": out.append((str(text), level)),
    })()
    return ctx, out


# ---------------------------------------------------------------- 清理/0 兼容/边界

def test_cleanup_zero_compat_and_architecture_boundaries():
    """清理旧路径/旧命令/旧参数/旧 sys/方案 A 未实施 + 底座边界/无 pack。"""
    import deeparche.orch.subagent as sub_mod
    import deeparche.product.orch.session_branch as branch_mod
    import deeparche.product.orch.cost_view as cost_mod
    import deeparche.builtin.subagent_tool as tool_mod

    # 旧方法/旧 helper/旧 sys 消费 0 残留
    for attr in ("set_parent_session_id", "rebind", "_can_access_child",
                 "child_cost_entries", "_list_persistent_subagents"):
        assert not hasattr(SubAgentManager, attr), attr
        assert not hasattr(sub_mod.SubAgentSessionService, attr) \
            if hasattr(sub_mod, "SubAgentSessionService") else True
    for attr in ("_task_child_refs", "_rewrite_task_refs",
                 "_task_ref_transform", "_copy_task_children_physical",
                 "_allocate_child_session_id", "_active_task_ids"):
        assert not hasattr(branch_mod, attr), attr
        assert not hasattr(branch_mod.SessionBranchService, attr), attr
    for attr in ("derive_parent_cost", "_payload", "_kind", "_tokens"):
        assert not hasattr(cost_mod, attr), attr
    assert not hasattr(tool_mod, "_normalize_label")
    assert not hasattr(tool_mod, "subagent_tasks")

    # production 源码（排除 tests）无旧 sys 事件/方案 A 符号
    prod_sources = [p for p in (code_dir / "deeparche").rglob("*.py")
                    if "tests" not in p.parts]
    joined = "\n".join(p.read_text(encoding="utf-8") for p in prod_sources)
    for banned in ("sys_subagent_result", "join_on_turn_end", "wait_joined"):
        assert banned not in joined, f"production 残留旧符号: {banned}"

    # 底座唯一 11 工具 + 原生 /subagent list/add/remove/cancel；无旧命令/
    # 无快捷/release/delete/rename；无旧 task_id 管理参数/描述
    reg = ToolRegistry()
    register_subagent_tool(reg, _MinManager())
    assert {n for n in reg.names if n.startswith("subagent")} == _TOOL_NAMES
    cmd = reg.find_command("/subagent")
    assert cmd is not None
    subs = set(cmd.grammar.subcommands or {})
    assert subs == {"list", "add", "remove", "cancel"}, subs
    for old in ("/subagent-cancel", "/subagent-release", "/subagent-delete",
                "/subagent-rename", "/subagent_list", "/subagent-add"):
        assert reg.find_command(old) is None, old
    for name in _TOOL_NAMES:
        meta = reg.get(name)
        props = meta.parameters["properties"]
        assert "task_id" not in props, (name, props)
        assert "task_id" not in str(meta.description), (name, meta.description)
        assert "view" not in props or name != "subagent_list"
    # 无模型 add/release 工具
    assert "subagent_add" not in reg.names
    assert "subagent_release" not in reg.names
    # 原生命令只使用注入 backend：handler 不从命令上下文回落 manager
    assert "ctx.subagent_mgr" not in Path(tool_mod.__file__).read_text(
        encoding="utf-8")

    # 产品无 subagent pack；builtin:subagent 唯一注册；model_info 不丢
    packs = code_dir / "deeparche" / "product" / "tools" / "packs"
    assert not list(packs.glob("*subagent*")), "不得产品化 subagent pack"
    spec = BUILTIN_PACKAGE_BY_NAME["subagent"]
    assert set(spec.tools) == _TOOL_NAMES and spec.commands == ("/subagent",)
    # product 回调保留 model_info
    preg = ToolRegistry()
    _prod_reg(preg, _MinManager(), providers={}, toml_config={},
              cost_presets={})
    assert "subagent" in preg.names and "model_info" in preg.names
    assert "/subagent" in preg.command_names()

    # 架构边界：builtin/subagent_tool 只 import core+builtin.limits
    tree = ast.parse(Path(tool_mod.__file__).read_text(encoding="utf-8"))
    mods = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            mods.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            mods.append(node.module)
    bad = [m for m in mods if m.startswith("deeparche.")
           and not m.startswith("deeparche.core")
           and m != "deeparche.builtin.limits"]
    assert not bad, bad
    src = Path(tool_mod.__file__).read_text(encoding="utf-8")
    assert ".state/" not in src and "subagent.json" not in src
    assert "deeparche.product" not in src
    assert "deeparche.orch" not in src

    # 方案 A 未实施：core/background/call_lease/call_grant/loop/tools 与
    # finish_subagents 保持；默认 wait_timeout/ms=0、max_total=0、max_depth=3
    defaults = parse_subagent_policy({})
    assert defaults["max_depth"] == 3 and defaults["max_total"] == 0
    assert defaults["max_concurrent"] == 0 and defaults["wait_timeout"] == 0
    assert defaults["wait_timeout_ms"] == 0 and defaults["max_turns_max"] == 0
    assert "finish_subagents" in (
        code_dir / "deeparche" / "orch" / "stream.py").read_text(
            encoding="utf-8")
    # 文档记录异步已知边界/RES-090
    ext = (code_dir / "deeparche" / "docs" / "extending.md").read_text(
        encoding="utf-8")
    contract = (code_dir / "deeparche" / "CONTRACT.md").read_text(
        encoding="utf-8")
    for doc in (ext, contract):
        assert "RES-090" in doc, "文档缺 RES-090 记录"
        assert "不会自动阻塞" in doc or "不自动阻塞" in doc
        assert "subagent_wait(subagent_id)" in doc
        assert "不自动续跑" in doc and "不要轮询" in doc
    print("✅ 清理/0 兼容：旧路径旧命令旧参数旧 sys 残留无 + 无 pack/边界 + 方案 A 未实施")


def test_prompt_mitigation_tool_descriptions_and_help():
    """工具描述/提示词缓解验收：后台不自动阻塞、wait 优先、不轮询、未等待勿当完成。"""
    reg = ToolRegistry()
    register_subagent_tool(reg, _MinManager())
    sub_desc = reg.get("subagent").description
    wait_desc = reg.get("subagent_wait").description
    for desc in (sub_desc, wait_desc):
        assert "后台任务不会自动阻塞当前回合结束" in desc, desc
        assert "若最终答复需要结果" in desc, desc
        assert "subagent_wait(subagent_id)" in desc, desc
        assert "不要轮询" in desc, desc
        assert "未等待的后台子代理不要当作已完成" in desc, desc
        assert "后续回合边界或显式 wait 可取回" in desc, desc
        assert "关闭/--task 会取消活动后台任务" in desc, desc
        assert "stale interrupted/unknown 不会自动续跑" in desc, desc
    assert "depends_on" in sub_desc and "subagent_id" in sub_desc
    cmd = reg.find_command("/subagent")
    for token in ("list", "add", "remove", "cancel", "subagent_id", "--flush"):
        assert token in cmd.help, cmd.help
    for banned in ("release", "delete", "rename", "/subagent-cancel"):
        assert banned not in cmd.help, (banned, cmd.help)
    print("✅ 提示词缓解验收：subagent/subagent_wait 描述 + /subagent help")


def test_tag_add_adopted_and_old_session_only_via_sessions():
    """/sessions tag 非切换/幂等/不改名单；tag+add 主代理入名单可管理；旧会话仅 /sessions 可读。"""
    work = Path(tempfile.mkdtemp(prefix="p4_compat_"))
    try:
        sdir = sessions_dir(work)
        store = make_session_store(sdir)
        ctx = make_ctx(str(work), confirm_result=True, with_snapshot=True,
                       store=store)
        ctx.emit = lambda text, level="info": None
        ctx.context.add_user("hi")
        ctx.context.flush_event_journal()
        from deeparche.product.orch.actions.base import save_session
        save_session(ctx, name="当前父会话")
        parent = ctx.current_session_id

        # 旧子代理会话（无名单状态）只可由 /sessions 读取，不自动入名单/不迁移
        old_sid = "ses-old-subagent"
        write_event_session(
            store, old_sid, "SYS", [{"role": "user", "content": "old"}],
            name="旧子代理", checkpoint={"agent_type": "subagent",
                                          "parent": "old-parent",
                                          "root": "old-root",
                                          "lineage": ["old-parent"]})
        _pmgr, _preg, pbackend = _prod_mgr(work, store, parent)
        assert pbackend.subagent_list()["total"] == 0, \
            "旧子代理不得自动入名单/不迁移"
        try:
            pbackend.subagent_status(old_sid)
        except ValueError as exc:
            assert "不在当前名单" in str(exc), exc
        else:
            raise AssertionError("旧子代理不在名单应拒绝")
        out: list[str] = []
        sctx = type("_S", (), {
            "session_mgr": store, "work_dir": str(work),
            "current_session_id": parent,
            "writer_owner": "test-root-owner",
            "emit": lambda self, text, level="info": out.append(str(text)),
        })()
        r_show = cmd_sessions(sctx, f"show {old_sid}")
        assert r_show.ok, (r_show, out)
        assert any(old_sid in t or "旧子代理" in t for t in out), out

        # 主代理手动 tag 为 subagent（非切换/不写名单）→ tag+add 后可管理
        before_no_roster = not (sdir / parent / ".state" / "subagent.json").exists()
        assert before_no_roster
        r_tag = cmd_sessions(sctx, f"tag {old_sid} main")
        assert r_tag.ok, (r_tag, out)
        assert sctx.current_session_id == parent, "tag 不切换当前会话"
        out.clear()
        r_sub = cmd_sessions(sctx, f"tag {old_sid} subagent")
        assert r_sub.ok, (r_sub, out)
        assert store.load_detail(old_sid)["checkpoint"].get("agent_type") \
            == "subagent"
        assert not (sdir / parent / ".state" / "subagent.json").exists(), \
            "tag 不得写名单"
        out.clear()
        r_idem = cmd_sessions(sctx, f"tag {old_sid} subagent")
        assert r_idem.ok and any("幂等" in t for t in out), out

        # /subagent add adopted 产品校验 + 入名单可管理（list/status/update/wait/remove）
        entry = pbackend.add_roster_entry(old_sid, "主代理入名单")
        assert entry["status"] == "adopted" and entry["label"] == "主代理入名单"
        assert entry["created_by"] == parent
        listed = pbackend.subagent_list()["entries"]
        assert listed[0]["subagent_id"] == old_sid
        assert pbackend.subagent_status(old_sid)["status"] == "adopted"
        assert pbackend.subagent_update(old_sid, "改名")["label"] == "改名"
        assert "adopted" in pbackend.subagent_wait(old_sid)
        assert pbackend.subagent_remove(old_sid)["removed"] is True
        # tag 回 main 后 add 拒绝（产品校验 agent_type=subagent）
        assert cmd_sessions(sctx, f"tag {old_sid} main").ok
        try:
            pbackend.add_roster_entry(old_sid)
        except ValueError as exc:
            assert "不是子代理" in str(exc) and "/sessions tag" in str(exc), exc
        else:
            raise AssertionError("primary 会话 add 应拒绝")
        # 目标会话未被 add 改动/未取 lease；旧会话仍完整
        assert store.writer_lease(old_sid) is None
        assert store.load_detail(old_sid)["meta"].name == "旧子代理"
        print("✅ tag 非切换/幂等/不写名单；tag+add 主代理可管理；旧会话仅 /sessions 可读")
    finally:
        import shutil
        shutil.rmtree(work, ignore_errors=True)


def main():
    test_cleanup_zero_compat_and_architecture_boundaries()
    test_prompt_mitigation_tool_descriptions_and_help()
    test_tag_add_adopted_and_old_session_only_via_sessions()
    print("\n阶段4 清理/0 兼容/边界/提示词缓解验收测试全部通过 ✅")


if __name__ == "__main__":
    setup_stdout()
    main()
