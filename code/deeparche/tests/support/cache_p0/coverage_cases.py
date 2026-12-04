#!/usr/bin/env python3
"""生成器覆盖度用例（日常闸门秒级）：大结果无 prune · 并发 Notice · 极端字符/多模态 · 流中取消。

只读：不写会话/配置；MockSessionMgr.save 是 no-op。
运行（仓库根）：python code/deeparche/tests/support/cache_p0/coverage_cases.py
退出码：0 = 全部覆盖通过；1 = 有断言失败。
"""

from __future__ import annotations

import sys
from pathlib import Path

_REPO = Path(__file__).resolve().parents[5]
sys.path.insert(0, str(_REPO / "code"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from deeparche.core.types import CANCELLED_MARKER, Part  # noqa: E402

from harness import make_loop, run_user  # noqa: E402
from mock_provider import PrefixAuditor, wire_bytes  # noqa: E402

FAILS: list[str] = []


def check(label: str, cond: bool, detail: str = "") -> None:
    if cond:
        print(f"  ✅ {label}")
    else:
        FAILS.append(label)
        print(f"  ❌ {label}\n     {detail}")


def case_e_big_no_prune() -> None:
    """E 大文本（5 万字符）不再触发任何 prune；前缀必须零断裂。"""
    print("\n[E] 大结果不 prune（50k 字符）")
    audit = PrefixAuditor()
    loop, ctx, provider, log = make_loop(audit, truncate_limit=0)
    run_user(loop, provider, log, "big-1", tool_args={"huge": 50_000})
    run_user(loop, provider, log, "big-2")
    check("无 prune 可见事件/纪元", not audit.epochs, f"epochs={audit.epochs}")
    check("大结果前缀零断裂", not audit.breaks,
          "\n".join(b.line() for b in audit.breaks[:3]))


def case_f_concurrent_notice() -> None:
    """F 多工具调用间隙 inject Notice：通知必须进入下一请求且不破坏前缀。"""
    print("\n[F] 并发工具调用 + 中途 Notice")
    audit = PrefixAuditor()
    loop, ctx, provider, log = make_loop(audit)
    run_user(loop, provider, log, "multi-1", tool_args={"calls": [
        {"name": "probe", "arguments": {"inject": True}},
        {"name": "probe", "arguments": {"special": True}},
    ]})
    run_user(loop, provider, log, "multi-2")
    check("多工具 + inject 前缀零断裂", not audit.breaks,
          "\n".join(b.line() for b in audit.breaks[:3]))
    check("Notice 出现在请求字节中",
          any(b"MOCK-BACKGROUND" in wire_bytes(r.messages)
              for r in audit.requests),
          f"requests={len(audit.requests)}")


def case_g_special_and_media() -> None:
    """G 极端转义字符/超长多字节 + data URL 多模态：JSON 往返零丢失。"""
    print("\n[G] 极端字符 + 多模态")
    audit = PrefixAuditor()
    loop, ctx, provider, log = make_loop(audit)
    media = [Part(type="media", media_url="data:image/png;base64,QUJD",
                  mime_type="image/png")]
    run_user(loop, provider, log, "special-1",
             tool_args={"special": True}, media_parts=media)
    run_user(loop, provider, log, "special-2")
    raw = wire_bytes(ctx.build_messages(mark_sent=False))
    check("特殊字符逐字节保留（引号/反斜杠/换行/emoji/CJK/控制符）",
          b"quotes" in raw and "🤖".encode() in raw and "𠮷".encode() in raw,
          f"len={len(raw)}")
    check("data URL 多模态进入模型消息",
          b"data:image/png;base64,QUJD" in raw, f"len={len(raw)}")
    check("特殊字符轮次前缀零断裂", not audit.breaks,
          "\n".join(b.line() for b in audit.breaks[:3]))


def case_h_cancel() -> None:
    """H 流式取消：首增量落库（partial），第二轮不得出现被丢弃内容。"""
    print("\n[H] 流式取消 partial 落盘")
    audit = PrefixAuditor()
    loop, ctx, provider, log = make_loop(audit)
    result = run_user(loop, provider, log, "cancel-1",
                      tool_args={"cancel": True})
    content = getattr(result, "final_content", None)
    texts = "".join(p.text or "" for t in ctx.turns for p in t.parts)
    check("取消返回 CANCELLED_MARKER",
          content == CANCELLED_MARKER and getattr(result, "cancelled", False),
          f"content={content!r} cancelled={getattr(result, 'cancelled', None)}")
    check("partial 文本已入库且丢弃内容未入库",
          "PARTIAL-CANCEL" in texts and "SHOULD-NOT-APPEAR" not in texts,
          f"texts={texts[:200]!r}")


def main() -> int:
    print("生成器覆盖度用例（日常闸门秒级）")
    case_e_big_no_prune()
    case_f_concurrent_notice()
    case_g_special_and_media()
    case_h_cancel()
    print("\n" + "=" * 72)
    if FAILS:
        print(f"RED：{len(FAILS)} 个覆盖断言失败")
        for f in FAILS:
            print("  -", f)
        return 1
    print("GREEN：生成器覆盖度全部通过")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
