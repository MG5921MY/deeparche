#!/usr/bin/env python3
"""工具默认值单源测试（F12 2026-09-16——persistent/subagent 默认收归 ToolLimits）。

背景（审计核实）：`persistent_max_tokens=2048` 默认散落 5 处；
`subagent_session_limit=50`/`subagent_list_limit=30` 硬编码在工具实现内
——违反"默认值只改 limits"维护规则。现收归 ToolLimits（配置键经
build_tool_limits 单点映射）。

A2 批（2026-10-16——同类收口的**调用点断言**）：此前本文件只断言 ToolLimits
自身（"单源里是什么值"），不断言**消费点是否真的从单源取值**——副本漂移
正是从消费点长出来的。本批补齐：
- `persistent_tool.register_persistent_tools` 未注入阈值 ⇒ 单源默认；
- `CommandContext` 的 persistent/compact 副本默认值 ⇒ 引用单源常量；
- `repo_map` 外层默认引用 ToolLimits、内层 helper 无第二份默认（改必填）；
- `orch/subagent_sessions` 侧不再持 50/30（None = 调用方注入）；
- 并行工具线程数（loop 与 execute_parallel 同常量）；
- `orch.runtime._DEFAULT_TURN_ARGS` 压缩四项引用单源。

运行：python tests/test_limits_single_source.py
"""

import os
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402


def test_limits_mapping():
    """三键映射：[tools.persistent] max_tokens / [tools.subagent] session_limit /
    subagent_list_limit → ToolLimits（出厂默认 8192/200/100 单源——
    2026-10-19 用户裁定放宽）。"""
    from deeparche.product.tools.registry import build_tool_limits

    lim = build_tool_limits({
        "persistent": {"max_tokens": 512, "total_max_tokens": 1024},
        "subagent": {"session_limit": 5, "list_limit": 7},
    })
    assert lim.persistent_max_tokens == 512
    assert lim.persistent_total_max_tokens == 1024
    assert lim.subagent_session_limit == 5
    assert lim.subagent_list_limit == 7
    d = build_tool_limits(None)
    assert (d.persistent_max_tokens, d.subagent_session_limit,
            d.subagent_list_limit) == (8192, 200, 100), "出厂默认单源"
    print("✅ ToolLimits 映射（单条/聚合 + 子代理 + 出厂默认）")


def test_persistent_limit_honored():
    """persistent_add 阈值经参数化 limits（超限拒绝——不依赖硬编码）。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.persistent_tool import register_persistent_tools

    class _Ctx:
        def inject_persistent(self, text, level="user"):
            return "e1"

        def list_persistent(self):
            return []

        def remove_persistent(self, entry_id):
            return True

    reg = ToolRegistry()
    register_persistent_tools(reg, context_getter=lambda: _Ctx(), max_tokens=4)
    out = reg.execute("persistent_add", {"text": "x" * 100})
    assert "超限" in out and "4" in out, f"阈值应生效（4）: {out}"
    print("✅ persistent 阈值参数化（超限拒绝——F12）")


def test_subagent_limits_honored():
    """subagent_session/list 默认条数经 limits 生效（5/7——非硬编码 50/30）。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.limits import ToolLimits
    from deeparche.builtin.subagent_tool import register_subagent_tool

    calls: list = []

    class _Mgr:
        def subagent_session(self, sid, query="", limit=200, offset=0, *,
                             before=None, max_chars=300,
                             include_tool_outputs=False):
            calls.append(("session", sid, limit, offset, before,
                          max_chars, include_tool_outputs))
            return {
                "subagent_id": sid, "entry": {"type": "x",
                                              "display_status": "completed"},
                "meta": {"name": "", "count": "0", "scope": "full",
                         "compaction_index": 0, "usage": {}},
                "messages": [], "query": query, "next_cursor": None,
            }

        def subagent_list(self, status=None, subagent_type="", limit=100,
                          offset=0):
            calls.append(("list", status, subagent_type, limit, offset))
            return {"entries": [], "total": 0, "roster_total": 0,
                    "active": 0, "max_concurrent": 0, "max_total": 0,
                    "total_calls": 0, "offset": offset}

    reg = ToolRegistry()
    register_subagent_tool(reg, _Mgr(), limits=ToolLimits(
        subagent_session_limit=5, subagent_list_limit=7))
    reg.execute("subagent_session", {"subagent_id": "s1"})
    reg.execute("subagent_list", {})
    assert calls == [("session", "s1", 5, 0, None, 300, False),
                     ("list", None, "", 7, 0)], \
        f"默认条数应经 limits: {calls}"
    # offset 透传（分页参数不丢失）
    reg.execute("subagent_session", {"subagent_id": "s2", "offset": 3})
    assert calls[-1] == ("session", "s2", 5, 3, None, 300, False), calls[-1]
    print("✅ subagent 默认条数经 limits（5/7——F12）")


def test_persistent_total_limit_honored():
    """聚合预算经 limits 生效（模板 total_max_tokens 不是死配置）。"""
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.persistent_tool import register_persistent_tools

    class _Ctx:
        def inject_persistent(self, text, level="user"):
            return "e1"

        def list_persistent(self):
            return []

        def remove_persistent(self, entry_id):
            return True

    reg = ToolRegistry()
    register_persistent_tools(reg, context_getter=lambda: _Ctx(),
                              max_tokens=100000, total_max_tokens=4)
    out = reg.execute("persistent_add", {"text": "x" * 100})
    assert "聚合" in out or "total" in out.lower(), f"聚合预算应生效: {out}"
    print("✅ persistent total_max_tokens 聚合预算实际生效")


def test_persistent_default_is_single_source():
    """A2②：未注入阈值 ⇒ 单源默认（调用点断言——此前只断言 ToolLimits）。

    判据：注册出的工具**描述**里的阈值 = `ToolLimits().persistent_max_tokens`
    （描述由 `max_tokens` 插值——它能反映真正生效的阈值）；显式注入仍优先。
    """
    from deeparche.core.tools import ToolRegistry
    from deeparche.builtin.limits import ToolLimits
    from deeparche.builtin.persistent_tool import register_persistent_tools

    lim = ToolLimits()
    reg = ToolRegistry()
    register_persistent_tools(reg, context_getter=lambda: None)   # 不传 max_tokens
    desc = reg.get("persistent_add").parameters["properties"]["text"]["description"]
    assert f"≤{lim.persistent_max_tokens} tokens" in desc, desc
    assert lim.persistent_max_tokens == 8192, "出厂默认（2026-10-19 放宽）"

    reg2 = ToolRegistry()
    register_persistent_tools(reg2, context_getter=lambda: None, max_tokens=512)
    desc2 = reg2.get("persistent_add").parameters["properties"]["text"]["description"]
    assert "≤512 tokens" in desc2, desc2
    print("✅ persistent 阈值默认单源（未注入 = ToolLimits；显式注入优先）")


def test_command_context_copies_are_single_source():
    """A2②/A2③：`CommandContext` 的副本默认值 == 单源常量（调用点断言）。"""
    from deeparche.builtin.limits import ToolLimits
    from deeparche.core.compaction import (
        DEFAULT_FORCE_RATIO,
        DEFAULT_HARD_RATIO,
        DEFAULT_SOFT_RATIO,
        DEFAULT_TAIL_TOKENS,
    )
    from deeparche.product.orch.actions.base import CommandContext

    ctx = CommandContext()
    assert ctx.persistent_max_tokens == ToolLimits().persistent_max_tokens == 8192
    got = (ctx.compact_soft, ctx.compact_hard, ctx.compact_force, ctx.compact_tail)
    assert got == (DEFAULT_SOFT_RATIO, DEFAULT_HARD_RATIO, DEFAULT_FORCE_RATIO,
                   DEFAULT_TAIL_TOKENS) == (0.5, 0.8, 0.9, 0), got
    print("✅ CommandContext 副本默认值单源（persistent 8192 / compact 四项）")


def test_max_parallel_tools_single_source():
    """A2⑥：并行度默认单源（`AgentLoop` 与 `execute_parallel` 同常量）。"""
    import inspect

    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import DEFAULT_MAX_PARALLEL_TOOLS, ToolRegistry

    assert DEFAULT_MAX_PARALLEL_TOOLS == 8, DEFAULT_MAX_PARALLEL_TOOLS
    assert inspect.signature(AgentLoop.__init__).parameters[
        "max_parallel_tools"].default == DEFAULT_MAX_PARALLEL_TOOLS
    assert inspect.signature(ToolRegistry.execute_parallel).parameters[
        "max_workers"].default == DEFAULT_MAX_PARALLEL_TOOLS
    print("✅ 并行工具线程数单源（loop / execute_parallel 同常量 = 8）")


def test_repo_map_limits_single_source():
    """A2⑤：repo_map 上限单源；内层 helper **无第二份默认**（改必填）。

    背景：内层 `scan_project(max_files=200)` / `build_repo_map(token_budget=1024)`
    是旧值，与单源（`ToolLimits.repo_map_max_files=500` /
    `repo_map_token_budget=2048`）**不同值** ⇒ 谁读哪处就被谁决定。
    """
    import inspect

    from deeparche.builtin import repo_map as rm
    from deeparche.builtin.limits import ToolLimits

    lim = ToolLimits()
    outer = inspect.signature(rm.build_repo_map_for_project).parameters
    assert outer["token_budget"].default == lim.repo_map_token_budget == 8192
    assert outer["max_files"].default == lim.repo_map_max_files == 2000
    for fn, param in ((rm.scan_project, "max_files"),
                      (rm.build_repo_map, "token_budget")):
        assert inspect.signature(fn).parameters[param].default \
            is inspect.Parameter.empty, \
            f"{fn.__name__}.{param} 不得再有默认值（旧值 200/1024 与单源不一致）"
    print("✅ repo_map 上限单源（外层引用 ToolLimits；内层必填）")


def test_orch_subagent_limit_fallback_is_bounded_and_documented():
    """A2④（2026-10-16 复核修正）：orch 侧 `limit` 的兜底必须**有界**。

    orch **不得**依赖 builtin（`scripts/check_dependencies.LAYER_RULES`：orch
    仅 {core, llm}）⇒ 拿不到 `ToolLimits`；唯一**配置面**是 `[tools]` 的两个
    同名键（由 `builtin/subagent_tool.py` 显式注入生效值，见
    `test_subagent_limits_honored`）。本层只留**有界兜底**。

    **为何不取 `None`（=不限）**：省略 `limit` 时把长子代理会话的**全部**消息
    灌进父上下文——那是静默的行为变化 + 上下文暴涨，不属于"收口"。本断言即
    防止兜底被再次改成无界（`None`）。
    """
    import inspect

    from deeparche.orch.subagent_sessions import (
        _LIST_LIMIT_FALLBACK,
        _SESSION_LIMIT_FALLBACK,
        SubAgentSessionService as M,
    )

    d1 = inspect.signature(M.session_info).parameters["limit"].default
    d2 = inspect.signature(M.list_subagents).parameters["limit"].default
    assert d1 == _SESSION_LIMIT_FALLBACK == 200, d1
    assert d2 == _LIST_LIMIT_FALLBACK == 100, d2
    assert isinstance(d1, int) and d1 > 0, f"兜底必须是有界正整数，实际 {d1!r}"
    assert isinstance(d2, int) and d2 > 0, f"兜底必须是有界正整数，实际 {d2!r}"
    print("✅ orch 侧 limit 兜底有界（200/100——防退化成「不限」无界）")


def test_runtime_turn_args_compaction_single_source():
    """A2⑦：`orch.runtime._DEFAULT_TURN_ARGS` 的压缩四项引用单源常量。"""
    from deeparche.core.compaction import (
        DEFAULT_FORCE_RATIO,
        DEFAULT_HARD_RATIO,
        DEFAULT_SOFT_RATIO,
        DEFAULT_TAIL_TOKENS,
    )
    from deeparche.orch.runtime import _DEFAULT_TURN_ARGS as d

    got = (d["compact_soft"], d["compact_hard"], d["compact_force"],
           d["compact_tail"])
    assert got == (DEFAULT_SOFT_RATIO, DEFAULT_HARD_RATIO, DEFAULT_FORCE_RATIO,
                   DEFAULT_TAIL_TOKENS) == (0.5, 0.8, 0.9, 0), got
    print("✅ runtime 默认 turn args 压缩四项单源")


def test_mcp_reconnect_backoff_single_source():
    """A2⑧：MCP 重连退避默认单源（管理器 None 兜底 = 常量；产品面无字面量）。"""
    import inspect

    from deeparche.builtin.mcp import DEFAULT_RECONNECT_BACKOFF_MAX, MCPManager
    from deeparche.core.tools import ToolRegistry

    assert DEFAULT_RECONNECT_BACKOFF_MAX == 60.0, DEFAULT_RECONNECT_BACKOFF_MAX
    assert MCPManager(ToolRegistry())._reconnect_backoff_max == \
        DEFAULT_RECONNECT_BACKOFF_MAX
    assert MCPManager(ToolRegistry(),
                      reconnect_backoff_max=5.0)._reconnect_backoff_max == 5.0

    from deeparche.product.orch import app as app_mod
    src = inspect.getsource(app_mod.make_mcp_manager)
    assert "DEFAULT_RECONNECT_BACKOFF_MAX" in src, \
        "产品面须引用单源常量（不得自带 60 字面量）"
    assert "reconnect_backoff_max=_backoff" in src, "产品面须透传给管理器"
    print("✅ MCP 重连退避默认单源（管理器 None 兜底 / 产品面无字面量）")


def test_legacy_flat_tools_keys_ignored():
    """旧 flat 键不再读取：同名 ToolLimits 字段保持默认。"""
    from deeparche.product.tools.registry import build_tool_limits

    legacy = build_tool_limits({
        "persistent_max_tokens": 1,
        "webfetch_timeout_s": 1,
        "skill_file_list_max": 1,
    })
    defaults = build_tool_limits({})
    assert legacy == defaults
    print("✅ 旧 flat [tools] 键被忽略（不读兼容路径）")


def test_batch_b_missing_keys_mapping():
    """批次 B：repo_map/webfetch/websearch 新键进入 ToolLimits。"""
    from deeparche.product.tools.registry import build_tool_limits

    lim = build_tool_limits({
        "repo_map": {"max_file_bytes": 1234},
        "webfetch": {"max_redirects": 4, "max_body_bytes": 5678},
        "websearch": {"max_results": 8},
    })
    assert lim.repo_map_max_file_bytes == 1234
    assert lim.webfetch_max_redirects == 4
    assert lim.webfetch_max_body_bytes == 5678
    assert lim.websearch_max_results == 8
    defaults = build_tool_limits({})
    assert defaults.repo_map_max_file_bytes == 2 * 1024 * 1024
    assert defaults.webfetch_max_redirects == 3
    assert defaults.webfetch_max_body_bytes == 2 * 1024 * 1024
    assert defaults.websearch_max_results == 5
    print("✅ 批次 B：repo_map/webfetch/websearch 新键映射与默认")


def test_webfetch_ssrf_limits_mapping_and_fallbacks():
    """SSRF 两键：默认单源、bool/list 映射与非法回退（不落入 int(raw)）。"""
    import warnings
    from deeparche.builtin.limits import ToolLimits
    from deeparche.product.tools.registry import build_tool_limits

    default = ToolLimits()
    assert default.webfetch_block_private_addresses is True
    assert default.webfetch_allowed_private_hosts == ()
    assert isinstance(default.webfetch_allowed_private_hosts, tuple)
    built = build_tool_limits({})
    assert built.webfetch_block_private_addresses is True
    assert built.webfetch_allowed_private_hosts == ()

    lim = build_tool_limits({"webfetch": {
        "block_private_addresses": False,
        "allowed_private_hosts": ["localhost", "*.corp.example",
                                  "10.0.0.0/8"],
    }})
    assert lim.webfetch_block_private_addresses is False
    assert isinstance(lim.webfetch_block_private_addresses, bool)
    assert lim.webfetch_allowed_private_hosts == (
        "localhost", "*.corp.example", "10.0.0.0/8")
    assert isinstance(lim.webfetch_allowed_private_hosts, tuple)

    assert build_tool_limits({"webfetch": {
        "block_private_addresses": " TRUE "}}).webfetch_block_private_addresses is True
    assert build_tool_limits({"webfetch": {
        "block_private_addresses": "false"}}).webfetch_block_private_addresses is False
    assert build_tool_limits({"webfetch": {
        "allowed_private_hosts": ("::1",)}}).webfetch_allowed_private_hosts == ("::1",)

    for bad in (1, 0, "yes", []):
        with warnings.catch_warnings(record=True) as got:
            warnings.simplefilter("always")
            out = build_tool_limits({"webfetch": {
                "block_private_addresses": bad}})
        msgs = " ".join(str(w.message) for w in got)
        assert "tools.webfetch.block_private_addresses" in msgs, (bad, msgs)
        assert out.webfetch_block_private_addresses is True, bad
        assert isinstance(out.webfetch_block_private_addresses, bool), bad

    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        mixed = build_tool_limits({"webfetch": {
            "allowed_private_hosts": ("localhost", 7, None, "10.0.0.0/8")}})
    msgs = " ".join(str(w.message) for w in got)
    assert "tools.webfetch.allowed_private_hosts" in msgs, msgs
    assert mixed.webfetch_allowed_private_hosts == ("localhost", "10.0.0.0/8")
    assert isinstance(mixed.webfetch_allowed_private_hosts, tuple)
    with warnings.catch_warnings(record=True) as got:
        warnings.simplefilter("always")
        fallback = build_tool_limits({"webfetch": {
            "allowed_private_hosts": "localhost,10.0.0.0/8"}})
    msgs = " ".join(str(w.message) for w in got)
    assert "tools.webfetch.allowed_private_hosts" in msgs, msgs
    assert fallback.webfetch_allowed_private_hosts == ()
    assert isinstance(fallback.webfetch_allowed_private_hosts, tuple)
    print("✅ webfetch SSRF 两键：默认单源 + bool/tuple 映射 + 非法回退")


def test_memory_limits_mapping_and_defaults():
    """统一记忆四键：[tools.memory] 映射/默认单源/0 语义/<0 按 0。"""
    from deeparche.builtin.limits import ToolLimits
    from deeparche.product.tools.registry import build_tool_limits

    defaults = ToolLimits()
    assert (defaults.memory_search_limit, defaults.memory_snippet_chars,
            defaults.memory_docs_file_max_bytes,
            defaults.memory_footer_reserve) == (10, 400, 2 * 1024 * 1024, 512)
    built = build_tool_limits({"memory": {
        "search_limit": 7, "snippet_chars": 123,
        "file_max_bytes": 4096, "footer_reserve": 64}})
    assert (built.memory_search_limit, built.memory_snippet_chars,
            built.memory_docs_file_max_bytes,
            built.memory_footer_reserve) == (7, 123, 4096, 64)
    assert build_tool_limits(
        {"memory": {"file_max_bytes": 0}}).memory_docs_file_max_bytes == 0
    assert build_tool_limits(
        {"memory": {"footer_reserve": -1}}).memory_footer_reserve == 0
    assert ToolLimits(memory_footer_reserve=-1).memory_footer_reserve == 0
    print("✅ memory 四键映射/默认/0 语义/<0 按 0 单源")


if __name__ == "__main__":
    tests = [test_limits_mapping, test_persistent_limit_honored,
             test_subagent_limits_honored,
             test_persistent_total_limit_honored,
        test_persistent_default_is_single_source,
             test_command_context_copies_are_single_source,
             test_max_parallel_tools_single_source,
             test_repo_map_limits_single_source,
             test_orch_subagent_limit_fallback_is_bounded_and_documented,
             test_runtime_turn_args_compaction_single_source,
             test_mcp_reconnect_backoff_single_source,
             test_legacy_flat_tools_keys_ignored,
             test_batch_b_missing_keys_mapping,
             test_webfetch_ssrf_limits_mapping_and_fallbacks,
             test_memory_limits_mapping_and_defaults]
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
        print(f"\n工具默认值单源: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n工具默认值单源全部通过 ✅（{len(tests)} 项）")
