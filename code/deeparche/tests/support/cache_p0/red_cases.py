#!/usr/bin/env python3
"""四个 P0 场景的红牌压测（当前代码应失败）。

A 注入：工具执行中 inject 后，下一请求是否仍含模型上一轮看到的内容。
B 通知：实时下一轮 vs resume 重建后的请求是否逐字节一致。
C 水位：mark_sent=False / clone / clear / 历史重建后水位是否仍准确。
D 顺序：进行中写穿 + 压缩标记时，messages_log 顺序是否等于最终模型顺序。

只读：不修改业务代码，不写会话/配置/临时文件。
运行（仓库根）：
    python code/deeparche/tests/support/cache_p0/red_cases.py
退出码：1 = 至少一个 P0 仍红（当前预期）；0 = 全部转绿。
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[5]
sys.path.insert(0, str(_REPO / "code"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from deeparche.core.context import ContextManager  # noqa: E402
from deeparche.core.types import Part, Turn  # noqa: E402
from deeparche.product.orch.checkpoint import (  # noqa: E402
    append_compaction_summary,
)
from deeparche.product.orch.turn_boundary import flush_turn_boundary  # noqa: E402

from harness import FakeBackground, make_loop, run_user  # noqa: E402
from mock_provider import PrefixAuditor, wire_bytes  # noqa: E402

FAILS: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ✅ {label}")
    else:
        FAILS.append(label)
        print(f"  ❌ {label}\n     {detail}")


def case_a() -> None:
    print("\n[A] 工具执行中 inject 后，第二轮请求是否保留模型看过的通知")
    audit = PrefixAuditor()
    loop, ctx, provider, log = make_loop(audit)
    # 第一轮：工具执行时注入；第二轮（同一 user turn）模型看到通知；
    # 第三轮（新 user）若前缀审计断裂，即为 P0-A。
    run_user(loop, provider, log, "u1", tool_args={"inject": True})
    run_user(loop, provider, log, "u2")
    # 正确语义：上一请求的每一条消息都必须出现在下一请求前缀里。
    check("第 N+1 请求包含第 N 请求全部历史字节",
          not audit.breaks,
          "\n".join(b.line() for b in audit.breaks[:3]) or "no break")
    if audit.breaks:
        print(f"  实测断裂：{audit.summary()} / 请求数={len(audit.requests)}")


def case_b() -> None:
    print("\n[B] 通知实时下一轮 vs resume 重建后的 payload")
    audit = PrefixAuditor()
    loop, ctx, provider, log = make_loop(audit)
    run_user(loop, provider, log, "u1")
    # 模拟 turn_boundary：后台结果注入 + 独立 notice 落盘
    flush_turn_boundary(background_runner=FakeBackground(["MOCK-BG"]),
                        context=ctx, messages_log=log,
                        components=None, work_dir=None)
    run_user(loop, provider, log, "u2")
    live = provider.last_messages or []
    # 当前 live 请求发生在最终 assistant 落盘前；resume 对比同一时点
    resume_log = log[:-1] if log and log[-1].get("role") == "assistant" else log
    # R5：resume 只重放 EventLog；目标由展示末条的 event_id 给出。
    resumed_ctx = ContextManager.from_events(
        "MOCK-SYSTEM", [e.to_dict() for e in ctx.events])
    target_event_id = (resume_log[-1].get("event_id")
                       if resume_log and isinstance(resume_log[-1], dict)
                       else None)
    resumed_ctx.apply_revert(target_event_id)
    resumed = resumed_ctx.build_messages(mark_sent=False)
    check("实时请求字节 == resume 重建请求字节",
          wire_bytes(live) == wire_bytes(resumed),
          f"live_n={len(live)} resumed_n={len(resumed)}\n"
          f"live={json.dumps(live, ensure_ascii=False)[:500]}\n"
          f"resume={json.dumps(resumed, ensure_ascii=False)[:500]}")


def case_c() -> None:
    print("\n[C] 水位/克隆/清空/历史重建后的发送边界")
    # C1：只读快照不得消费/改写事件；主请求仍含通知
    ctx = ContextManager("SYS")
    ctx.add_user("u1")
    ctx.build_messages()
    ctx.add_user("u2")
    ctx.inject("NOTICE")
    snap = ctx.build_messages(mark_sent=False)
    main = ctx.build_messages()
    check("mark_sent=False 零副作用，主请求仍含通知",
          wire_bytes(snap) == wire_bytes(main)
          and "NOTICE" in (main[-1].get("content") or ""),
          f"snap_last={snap[-1]!r} main_last={main[-1]!r}")

    # C2：apply_system_spec 保留发送/送达边界并更新 system（B-2a 迁移）
    ctx = ContextManager("SYS")
    ctx.add_user("u1")
    ctx.build_messages()
    ctx.mark_delivered()
    sent, delivered = ctx.sent_ids, ctx.delivered_ids
    from deeparche.core.context import SystemPromptSpec  # noqa: E402
    ctx.apply_system_spec(SystemPromptSpec.from_sections({"identity": "SYS2"}))
    check("apply_system_spec 保留 sent/delivered 并更新 system",
          ctx.sent_ids == sent
          and ctx.delivered_ids == delivered
          and ctx.system_message == "SYS2",
          f"sent={ctx.sent_ids} delivered={ctx.delivered_ids} "
          f"system={ctx.system_message!r}")

    # C3：clear 重置发送/送达 ID
    ctx = ContextManager("SYS")
    ctx.add_user("u1")
    ctx.build_messages()
    ctx.mark_delivered()
    ctx.clear()
    check("clear() 重置 sent/delivered ID",
          ctx.sent_ids == set() and ctx.delivered_ids == set(),
          f"sent={ctx.sent_ids} delivered={ctx.delivered_ids}")

    # C4：历史重建后通知必须是独立事件，不得折进已发送 user
    ctx = ContextManager("SYS")
    ctx.reset_with_turns([Turn(role="user", parts=[Part(type="text", text="old")])])
    ctx.inject("NOTICE")
    msgs = ctx.build_messages()
    check("历史重建后通知独立追加，不改写 old",
          (msgs[1].get("content") or "") == "old"
          and "NOTICE" in (msgs[-1].get("content") or ""),
          f"msgs={msgs[-2:]}")

    # C5：历史缩短/视图重建后发送 ID 不得悬空
    ctx = ContextManager("SYS")
    ctx.add_user("u1")
    ctx.add_user("u2")
    ctx.build_messages()
    ctx.reset_with_turns(ctx.turns[:1])
    check("turns 缩短后 sent IDs 不悬空",
          not ctx.sent_ids,
          f"sent={ctx.sent_ids} len={len(ctx.turns)}")


def case_d() -> None:
    print("\n[D] 工具调用回合：messages_log 写入顺序 vs 最终模型顺序")
    audit = PrefixAuditor()
    loop, ctx, provider, log = make_loop(audit)
    run_user(loop, provider, log, "u1", tool_args={})
    live = ctx.build_messages(mark_sent=False)
    log_roles = [m.get("role") for m in log if "compaction" not in m]
    live_roles = [m.get("role") for m in live[1:]]
    check("messages_log 顺序 == 最终模型顺序（user 起点 append）",
          log_roles == live_roles,
          f"log={log_roles} live={live_roles}")

def main() -> int:
    print("P0 红牌压测（当前代码预期失败；只读，不落盘）")
    case_a()
    case_b()
    case_c()
    case_d()
    print("\n" + "=" * 72)
    if FAILS:
        print(f"RED：{len(FAILS)} 个 P0 断言失败（预期）")
        for f in FAILS:
            print("  -", f)
        return 1
    print("GREEN：全部 P0 断言通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
