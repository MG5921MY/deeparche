"""请求投影历史清理（PLAN-000073）——core 契约测试。

覆盖：
- `CleanupSettings` / `CleanupRule` / `CleanupPlan` 配置校验与形状；
- 历史媒体清理、去重、当前媒体/当前工具批次保护；
- 历史 tool_result 清理与 `tool_call_id` 对齐；
- `older_than_turns` 边界；
- 关闭时零清理；
- EventLog 原文不变、请求投影变化；
- 重启后 active plan 可重建 / restore；
- `/cleanup` 手动命令语法与未知参数报错。
"""

import os
import sys

code_dir = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, code_dir)
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: E402

from deeparche.core.context import (  # noqa: E402
    KIND_BRANCH,
    KIND_CLEANUP,
    KIND_CLEANUP_RESTORE,
    KIND_RESET,
    ContextManager,
)
from deeparche.core.request_cleanup import (  # noqa: E402
    CleanupRule,
    CleanupSettings,
    CleanupTarget,
    ContextCleanupService,
    active_plans_from_events,
    measure_serialized_payload_bytes,
)
from deeparche.core.types import Part, Turn  # noqa: E402
from deeparche.product.orch.actions.base import CommandContext  # noqa: E402
from deeparche.product.orch.actions.cleanup import cmd_cleanup  # noqa: E402


def _media(b64: str = "aGVsbG8=", *, mime: str = "image/png",
           path: str = "/tmp/a.png") -> Part:
    return Part(type="media", media_base64=b64, mime_type=mime,
                media_path=path)


def _deliver(ctx: ContextManager) -> None:
    ctx.build_messages(mark_sent=True)
    ctx.mark_delivered()


def _ctx(*, enabled: bool = True, auto_mode: str = "on_413",
         auto_older: int = 12) -> ContextManager:
    return ContextManager("SYS", cleanup=CleanupSettings(
        enabled=enabled,
        manual_categories=("media", "tool_results"),
        auto_mode=auto_mode,
        auto_categories=("media",),
        auto_older_than_turns=auto_older,
    ))


def test_cleanup_settings_and_plan_shape():
    s = CleanupSettings(enabled=True, manual_categories=("media", "media"),
                        auto_categories=("tool_results",))
    assert s.manual_categories == ("media",)
    assert s.auto_categories == ("tool_results",)
    for bad in ("x", "tools"):
        try:
            CleanupSettings(manual_categories=(bad,))
        except ValueError as exc:
            assert bad in str(exc), exc
        else:
            raise AssertionError(f"未知类别 {bad!r} 应报错")
    try:
        CleanupSettings(auto_mode="nope")
    except ValueError as exc:
        assert "auto_mode" in str(exc), exc
    else:
        raise AssertionError("非法 auto_mode 应报错")
    try:
        CleanupSettings(auto_older_than_turns=-1)
    except ValueError as exc:
        assert "auto_older_than_turns" in str(exc), exc
    else:
        raise AssertionError("负 auto_older_than_turns 应报错")

    ctx = _ctx()
    ctx.add_user("u1", [_media()])
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a1")]))
    _deliver(ctx)
    ctx.add_user("u2")
    plan = ctx.cleanup_plan(categories=("media",), scope="before_current")
    assert len(plan.targets) == 1
    target = plan.targets[0]
    assert target.category == "media"
    assert target.media_id
    assert "[media omitted:" in target.placeholder
    assert plan.before_bytes > plan.after_bytes
    assert plan.cache_cold is True
    assert plan.placeholders
    print("✅ cleanup settings / plan 形状")


def test_media_cleanup_current_protected_and_original_preserved():
    ctx = _ctx()
    ctx.add_user("u1", [_media(b64="b2xk")])
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a1")]))
    _deliver(ctx)
    ctx.add_user("u2", [_media(b64="bmV3")])
    before_events = [e.to_dict() for e in ctx.events]

    plan = ctx.cleanup_plan(categories=("media",), scope="before_current")
    assert len(plan.targets) == 1, plan.targets
    ctx.apply_cleanup_plan(plan)
    msgs = ctx.build_messages(mark_sent=False)
    # u1（历史）被占位；u2（当前）媒体保留
    assert "media omitted" in str(msgs[1])
    assert "b2xk" not in str(msgs[1])
    assert "bmV3" in str(msgs[3])
    # EventLog / turns 原文不变
    assert ctx.turns[0].parts[1].media_base64 == "b2xk"
    after_events = [e.to_dict() for e in ctx.events]
    assert before_events == after_events[:len(before_events)]
    assert any(e.kind == KIND_CLEANUP for e in ctx.events)
    print("✅ 历史媒体清理 + 当前媒体保护 + EventLog 原文不变")


def test_media_dedup_orders_oldest():
    ctx = _ctx()
    ctx.add_user("u1", [_media(b64="c2FtZQ==")])
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a1")]))
    ctx.add_user("u2", [_media(b64="c2FtZQ==")])
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a2")]))
    _deliver(ctx)
    ctx.add_user("u3")
    plan = ctx.cleanup_plan(categories=("media",), scope="before_current")
    assert len(plan.targets) == 2, plan.targets
    assert plan.targets[0].reason == "dedup"
    assert plan.targets[1].reason == "manual"
    ctx.apply_cleanup_plan(plan)
    text = str(ctx.build_messages(mark_sent=False))
    # scope=before_current 的语义是清理该范围内全部历史媒体；dedup 只改变
    # 目标顺序/原因（旧副本先标 dedup），不留下第二份 base64。
    assert text.count("[media omitted:") == 2
    assert "c2FtZQ==" not in text
    print("✅ 媒体去重（旧副本先标 dedup，范围清理不残留 base64）")


def test_tool_result_cleanup_preserves_pairing():
    ctx = _ctx()
    ctx.add_user("u1")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="tool_call", tool_call_id="c1", tool_name="shell",
             tool_arguments={"cmd": "echo hi"}),
    ]))
    ctx.add_tool_result("c1", "shell", "long output")
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="done")]))
    _deliver(ctx)
    # 当前回合工具批次（在最后一个 user 之后）——必须保护
    ctx.add_user("current")
    ctx.add_assistant(Turn(role="assistant", parts=[
        Part(type="tool_call", tool_call_id="c2", tool_name="shell",
             tool_arguments={"cmd": "date"}),
    ]))
    ctx.add_tool_result("c2", "shell", "current output")

    plan = ctx.cleanup_plan(categories=("tool_results",),
                            scope="before_current")
    assert len(plan.targets) == 1, plan.targets
    assert plan.targets[0].tool_call_id == "c1"
    ctx.apply_cleanup_plan(plan)
    msgs = ctx.build_messages(mark_sent=False)
    tools = [m for m in msgs if m.get("role") == "tool"]
    assert tools[0]["tool_call_id"] == "c1"
    assert tools[0]["content"].startswith("[tool result cleaned:")
    assert tools[1]["content"] == "current output"
    assert "c1" in tools[0]["content"]
    # assistant.tool_calls 不被破坏
    assistant = [m for m in msgs
                 if m.get("role") == "assistant" and m.get("tool_calls")]
    assert assistant and assistant[0]["tool_calls"][0]["id"] == "c1"
    # 原文保留
    assert ctx.turns[2].parts[0].tool_result == "long output"
    print("✅ tool_result 清理 + tool_call_id 对齐 + 当前工具批次保护")


def test_older_than_turns_boundary():
    ctx = _ctx(auto_mode="older_than_turns", auto_older=12)
    for i in range(12):
        ctx.add_user(f"u{i}", [_media(b64=f"bWVkaWEt{i}")])
        ctx.add_assistant(Turn(role="assistant",
                               parts=[Part(type="text", text=f"a{i}")]))
    _deliver(ctx)
    ctx.add_user("current")
    plan = ctx.cleanup_plan(categories=("media",),
                            scope="older_than_turns", older_than_turns=12)
    assert len(plan.targets) == 1, plan.targets
    assert plan.targets[0].event_id == ctx.turns[0].event_id
    # 保留最近 13 个 user 回合（含 current）⇒ 12 时只清第 1 个
    plan2 = ctx.cleanup_plan(categories=("media",),
                             scope="older_than_turns", older_than_turns=13)
    assert plan2.targets == []
    print("✅ older_than_turns 边界（当前/最近 N 回合保护）")


def test_disabled_zero_cleanup():
    ctx = _ctx(enabled=False)
    ctx.add_user("u1", [_media()])
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a1")]))
    _deliver(ctx)
    ctx.add_user("u2")
    try:
        ctx.cleanup_plan(categories=("media",), scope="before_current")
    except ValueError as exc:
        assert "disabled" in str(exc)
    else:
        raise AssertionError("cleanup disabled 时应拒绝创建计划")
    assert not any(e.kind == KIND_CLEANUP for e in ctx.events)
    assert ctx.cleanup_settings.enabled is False
    print("✅ 关闭时零清理 / 零事件")


def test_restart_rebuilds_active_plans_and_restore():
    ctx = _ctx()
    ctx.add_user("u1", [_media()])
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a1")]))
    _deliver(ctx)
    ctx.add_user("u2")
    plan = ctx.cleanup_apply(categories=("media",), scope="before_current")
    events = [e.to_dict() for e in ctx.events]
    # 重启恢复：显式传入 enabled 配置，active plan 应恢复生效
    rebuilt = ContextManager.from_events(
        "SYS", events, cleanup=ctx.cleanup_settings)
    assert len(rebuilt.cleanup_status()["active"]) == 1
    assert "media omitted" in str(rebuilt.build_messages(mark_sent=False))
    rebuilt.cleanup_restore(plan.op_id)
    assert "media omitted" not in str(rebuilt.build_messages(mark_sent=False))
    assert any(e.kind == KIND_CLEANUP_RESTORE for e in rebuilt.events)
    print("✅ 重启后 active plan 重建 / restore")


def test_enabled_false_is_master_switch_and_reenable_restores():
    """enabled=false = 总开关：不应用 overlay；active/restore/重启语义保留。"""
    ctx = _ctx()
    ctx.add_user("u1", [_media()])
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a1")]))
    _deliver(ctx)
    ctx.add_user("u2")
    plan = ctx.cleanup_apply(categories=("media",), scope="before_current")
    events = [e.to_dict() for e in ctx.events]

    disabled = ContextManager.from_events("SYS", events)  # 默认 disabled
    text = str(disabled.build_messages(mark_sent=False))
    assert "media omitted" not in text, "disabled 不得应用 active overlay"
    assert "aGVsbG8=" in text, "disabled 必须保留原始媒体"
    assert len(disabled.cleanup_status()["active"]) == 1, \
        "disabled 只停应用，不删除 active plan"
    try:
        disabled.cleanup_plan(categories=("media",), scope="before_current")
    except ValueError as exc:
        assert "disabled" in str(exc)
    else:
        raise AssertionError("disabled 必须拒绝新建 cleanup plan")

    # 重新启用（新 ContextManager + 原事件）→ active plan 恢复
    enabled = ContextManager.from_events(
        "SYS", events, cleanup=ctx.cleanup_settings)
    assert "media omitted" in str(enabled.build_messages(mark_sent=False))

    # disabled 下 restore 仍可用；撤销后请求投影恢复原文
    disabled.cleanup_restore(plan.op_id)
    assert "media omitted" not in str(
        disabled.build_messages(mark_sent=False))
    assert disabled.cleanup_status()["active"] == []
    print("✅ enabled=false 总开关（零 overlay / active 保留 / restore / 重启恢复）")


def test_manual_command_syntax_and_errors():
    ctx = _ctx()
    ctx.add_user("u1", [_media()])
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a1")]))
    _deliver(ctx)
    ctx.add_user("u2")
    out: list[tuple[str, str]] = []
    cctx = CommandContext(
        context=ctx, emit=lambda text, level="info": out.append((level, text)))

    cmd_cleanup(cctx, "status")
    assert any("清理开关" in text for _level, text in out)
    out.clear()
    cmd_cleanup(cctx, "preview media before_current")
    assert any("预览" in text for _level, text in out)
    assert not any(e.kind == KIND_CLEANUP for e in ctx.events), \
        "preview 不得写事件"
    out.clear()
    cmd_cleanup(cctx, "apply media before_current")
    assert any("已应用 cleanup" in text for _level, text in out)
    assert sum(1 for e in ctx.events if e.kind == KIND_CLEANUP) == 1
    op_id = ctx.cleanup_status()["active"][0]["op_id"]
    out.clear()
    cmd_cleanup(cctx, "status --ids")
    assert [text for _level, text in out] == [op_id], out
    out.clear()
    cmd_cleanup(cctx, "restore " + op_id)
    assert any("已恢复" in text for _level, text in out)
    assert sum(1 for e in ctx.events
               if e.kind == KIND_CLEANUP_RESTORE) == 1

    out.clear()
    cmd_cleanup(cctx, "preview nope before_current")
    assert out and out[-1][0] == "err"
    out.clear()
    cmd_cleanup(cctx, "preview media sometimes")
    assert out and out[-1][0] == "err"
    out.clear()
    cmd_cleanup(cctx, "apply media")
    assert out and out[-1][0] == "err"
    print("✅ /cleanup status/preview/apply/restore + 未知参数报错")


def test_measure_serialized_payload_bytes_consistency():
    import json

    from deeparche.core.context import RequestProjector
    turns = [Turn(role="user", parts=[Part(type="text", text="你好")])]
    view = RequestProjector.project("SYS", [{"name": "t"}], turns)
    n = measure_serialized_payload_bytes(view)
    expected = json.dumps(
        {"tools": [{"name": "t"}],
         "messages": [{"role": "system", "content": "SYS"},
                      {"role": "user", "content": "你好"}]},
        ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    assert n == len(expected.encode("utf-8")), (n, len(expected.encode()))
    bigger = RequestProjector.project(
        "SYS", [{"name": "t"}],
        [Turn(role="user", parts=[
            Part(type="media", media_base64="QUJDRA==", mime_type="image/png")])])
    assert measure_serialized_payload_bytes(bigger) > n
    # plan 的 after 必须真的更小
    ctx = _ctx()
    ctx.add_user("u1", [_media(b64="QUJDRA==")])
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a1")]))
    _deliver(ctx)
    ctx.add_user("u2")
    plan = ctx.cleanup_plan(categories=("media",), scope="before_current")
    assert plan.after_bytes < plan.before_bytes
    print("✅ measure_serialized_payload_bytes（base64/JSON 一致）")


def test_cleanup_rule_plan_roundtrip_and_invalid_target():
    from deeparche.core.request_cleanup import (
        CleanupPlan,
        CleanupRule,
        CleanupTarget,
    )
    target = CleanupTarget(
        event_id="e1", part_index=1, category="media", reason="manual",
        original_bytes=10, placeholder="[media omitted: x]",
        media_id="abc", mime_type="image/png")
    rule = CleanupRule(op_id="op1", categories=("media",),
                       scope="before_current", reason="manual")
    plan = CleanupPlan(op_id="op1", rule=rule, targets=[target],
                       before_bytes=100, after_bytes=50,
                       placeholders={"e1:1:media": target.placeholder},
                       cache_cold=True)
    loaded = CleanupPlan.from_dict(plan.to_dict())
    assert loaded.op_id == "op1"
    assert loaded.targets[0].category == "media"
    assert loaded.placeholders == plan.placeholders
    try:
        CleanupTarget.from_dict({"category": "bogus"})
    except ValueError as exc:
        assert "bogus" in str(exc)
    else:
        raise AssertionError("非法 CleanupTarget.category 应报错")
    print("✅ CleanupRule/CleanupPlan 序列化 + 非法目标校验")


def test_auto_older_than_turns_boundary_once():
    ctx = _ctx(auto_mode="older_than_turns", auto_older=2)
    for i in range(3):
        ctx.add_user(f"u{i}", [_media(b64=f"YXV0by17i")])
        ctx.add_assistant(Turn(role="assistant",
                               parts=[Part(type="text", text=f"a{i}")]))
    _deliver(ctx)
    ctx.add_user("current")
    plan = ctx.maybe_auto_cleanup_older_than_turns()
    assert plan is not None and plan.targets
    assert sum(1 for e in ctx.events if e.kind == KIND_CLEANUP) == 1
    # 同一回合重复调用：已覆盖目标 → 不再新建规则
    assert ctx.maybe_auto_cleanup_older_than_turns() is None
    assert sum(1 for e in ctx.events if e.kind == KIND_CLEANUP) == 1
    print("✅ older_than_turns 回合边界自动清理（每回合一次）")


def test_display_projection_shows_original_and_cleanup_marker():
    """展示投影：原文仍可见 + cleanup 作为 control 标记（PLAN-000073 §7.4）。"""
    from deeparche.orch.transcript import DisplayProjector, ROLE_CONTROL

    ctx = _ctx()
    ctx.add_user("u1", [_media(b64="b3JpZ2luYWw=")])
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a1")]))
    _deliver(ctx)
    ctx.add_user("u2")
    plan = ctx.cleanup_apply(categories=("media",), scope="before_current")
    records = DisplayProjector.project(ctx.events)
    assert any(r.kind == KIND_CLEANUP and r.role == ROLE_CONTROL
               for r in records), "cleanup 事件应作为展示 control 标记"
    original = [r for r in records
                if r.kind == "turn" and "b3JpZ2luYWw=" in str(r.payload)]
    assert original, "展示投影必须保留原文（不得复用清理后的 turns）"
    assert any(r.kind == KIND_CLEANUP and plan.op_id in str(r.payload)
               for r in records)
    print("✅ 展示投影：原文 + cleanup control 标记")


def test_manual_command_disabled_status_restore():
    ctx = _ctx()
    ctx.add_user("u1", [_media()])
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a1")]))
    _deliver(ctx)
    ctx.add_user("u2")
    plan = ctx.cleanup_apply(categories=("media",), scope="before_current")
    events = [e.to_dict() for e in ctx.events]
    resumed = ContextManager.from_events("SYS", events)  # core 默认 disabled
    assert "media omitted" not in str(
        resumed.build_messages(mark_sent=False)), \
        "disabled 不得应用 active overlay"
    assert len(resumed.cleanup_status()["active"]) == 1
    out: list[tuple[str, str]] = []
    cctx = CommandContext(
        context=resumed,
        emit=lambda text, level="info": out.append((level, text)))
    cmd_cleanup(cctx, "status")
    assert any("disabled" in text for _level, text in out)
    assert any("active cleanup" in text for _level, text in out)
    out.clear()
    cmd_cleanup(cctx, "preview media before_current")
    assert out and out[-1][0] == "err"
    out.clear()
    cmd_cleanup(cctx, "restore " + plan.op_id)
    assert any("已恢复" in text for _level, text in out)
    assert resumed.cleanup_status()["active"] == []
    print("✅ disabled：零 overlay / status 可看 / preview 拒绝 / restore 可撤销")


def test_cleanup_bounded_to_context_window():
    """Phase 3a：cleanup 只作用于当前模型窗口；窗口外目标不再进计划。"""
    from deeparche.core.types import Turn

    ctx = _ctx()
    ctx.add_user("old-media", [_media(b64="b2xk")])
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a1")]))
    for i in range(2, 6):
        ctx.add_user(f"u{i}")
        ctx.add_assistant(Turn(role="assistant", parts=[
            Part(type="text", text=f"a{i}")]))
    ctx.build_request(mark_sent=True)
    ctx.mark_delivered()
    before_events = len(ctx.events)
    tail = next(t.event_id for t in ctx.turns
                if t.role == "user" and (t.text or "") == "u5")
    ctx.apply_compaction({
        "summary": "SUM", "source": "model", "index": 1,
        "tail_start_id": tail, "pinned_ids": [], "prefix_ids": [],
    })
    # 历史媒体仍在事件真源中，但不在当前模型窗口。
    assert any("b2xk" in str(e.payload) for e in ctx.events)
    assert not any("b2xk" in str(t.parts) for t in ctx.turns)
    plan = ctx.cleanup_plan(categories=("media",), scope="before_current")
    assert plan.targets == [], plan.targets
    assert len(ctx.events) >= before_events + 1
    window_ids = set(ctx.context_window.event_ids)
    assert set(ctx._usage) <= window_ids
    assert ctx._sent_ids <= window_ids
    assert ctx._delivered_ids <= window_ids
    print("✅ cleanup 目标有界到当前模型窗口（历史仍留事件真源）")


def test_boundary_active_plans_with_reset_revert_and_target_stub():
    """窗口边界派生：reset 裁剪；revert 目标按 event id 解析（不拉全量）。"""
    def _apply(ctx, op_id):
        plan = ctx.cleanup_plan(categories=("media",),
                                scope="before_current")
        plan.op_id = op_id
        plan.rule = CleanupRule(
            op_id=op_id, categories=plan.rule.categories,
            scope=plan.rule.scope,
            older_than_turns=plan.rule.older_than_turns,
            reason=plan.rule.reason, created_at=plan.rule.created_at)
        ctx.apply_cleanup_plan(plan)
        return plan

    ctx = _ctx()
    ctx.add_user("u1", [_media()])
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a1")]))
    _deliver(ctx)
    ctx.add_user("u2")
    old = _apply(ctx, "cln-old")
    ctx.clear()
    ctx.ensure_epoch("SYS", [])
    ctx.add_user("post-reset", [_media(b64="bmV3")])
    ctx.add_assistant(Turn(role="assistant",
                           parts=[Part(type="text", text="a2")]))
    _deliver(ctx)
    ctx.add_user("current")
    new = _apply(ctx, "cln-new")
    events = [e.to_dict() for e in ctx.events]
    control = [e for e in events if e["kind"] in (
        KIND_CLEANUP, KIND_CLEANUP_RESTORE, KIND_RESET, KIND_BRANCH)]
    active = active_plans_from_events(control)
    assert [p.op_id for p in active] == [new.op_id], active
    assert old.op_id not in {p.op_id for p in active}

    revert_ctx = _ctx()
    for i in range(6):
        revert_ctx.add_user(f"r{i}")
        revert_ctx.add_assistant(Turn(
            role="assistant", parts=[Part(type="text", text=f"b{i}")]))
    _deliver(revert_ctx)
    revert_ctx.add_user("with-media", [_media()])
    revert_ctx.add_assistant(Turn(role="assistant",
                                  parts=[Part(type="text", text="b6")]))
    _deliver(revert_ctx)
    revert_ctx.add_user("current")
    baseline = _apply(revert_ctx, "cln-revert")
    assert len(baseline.targets) == 1, baseline.targets
    revert_ctx.add_assistant(Turn(role="assistant",
                                  parts=[Part(type="text", text="b7")]))
    target_id = str(revert_ctx.add_user("later").event_id)
    revert_ctx.apply_revert(target_id)
    events = [e.to_dict() for e in revert_ctx.events]
    control = [e for e in events if e["kind"] in (
        KIND_CLEANUP, KIND_CLEANUP_RESTORE, KIND_RESET, KIND_BRANCH)]
    assert active_plans_from_events(control) == [], \
        "revert 目标缺席时保守清空（窗口加载必须显式解析目标）"
    target_event = next(e for e in events if e["event_id"] == target_id)
    resolved = sorted(control + [target_event],
                      key=lambda e: int(e["seq"]))
    assert [p.op_id for p in active_plans_from_events(resolved)] == \
        [baseline.op_id]
    print("✅ 边界 active plan：reset 裁剪 / revert 目标解析 / 无目标保守清空")


if __name__ == "__main__":
    setup_stdout()
    fns = [v for k, v in sorted(globals().items())
           if k.startswith("test_") and callable(v)]
    failed = 0
    for fn in fns:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"context cleanup 测试: {len(fns) - failed}/{len(fns)} 通过，"
              f"{failed} 失败")
        sys.exit(1)
    print(f"context cleanup 测试全部通过 ✅（{len(fns)} 项）")
