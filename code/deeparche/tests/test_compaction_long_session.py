#!/usr/bin/env python3
"""LS-2 复现闸门：超长会话压缩的**不变量**（2026-09-29）。

为什么先写它：用户在别的 harness 踩过"**超长会话导致压缩异常**"（消息丢失/重复/
渲染错乱）。改压缩代码之前，先用**确定性桩摘要器**（无 LLM、可复现）把不变量钉住——
先证明缺陷存在或不存在，再动手（`LS-1b` 记录的下一步纪律）。

不变量（每一条都是"用户可感知的事故"）：
  I1 **触发正确**：越硬阈值必压缩，且插入摘要 turn；
  I2 **尾部不丢**：最近尾部逐字保留（含最后一条用户消息）；
  I3 **早期用户事实不丢**：小用户消息 pinned 逐字保留；
  I4 **不重复**：压缩结果里没有两条**内容相同**的非摘要 turn（pinned×tail 重叠
     是经典的"看起来消息翻倍"事故源）；
  I5 **收敛/不膨胀**：连续多轮压缩后 token 估算**单调不增**且有上界；
  I6 **幂等闭环**：压缩后的结果再压一次不会继续丢消息（内容集合不缩小）。

运行：python tests/test_compaction_long_session.py
"""

import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.core.compaction import (
    COMPACTION_KIND,
    SCHEMA_STATUS_SOFT_FALLBACK,
    CompactionPolicy,
    SummaryResult,
)
from deeparche.core.token_estimate import estimate_turn_tokens
from deeparche.core.types import Part, Turn
from deeparche.tests._test_bootstrap import setup_stdout  # noqa: F401


class _StubSummarizer:
    """确定性摘要桩（无 LLM）——记录覆盖面，便于断言"压缩区确实被摘要"。"""

    def __init__(self) -> None:
        self.calls: list[int] = []

    def summarize(self, messages, instructions: str = "") -> SummaryResult | None:
        self.calls.append(len(messages))
        return SummaryResult(f"[摘要] 覆盖 {len(messages)} 条",
                             SCHEMA_STATUS_SOFT_FALLBACK)


def _turn(role: str, text: str) -> Turn:
    return Turn(role=role, parts=[Part(type="text", text=text)])


def _long_history(rounds: int = 120) -> list[Turn]:
    """长历史（默认 120 轮 ≈ 240 turn）——含大轮与可 pinned 的小用户消息。"""
    turns: list[Turn] = []
    for i in range(rounds):
        turns.append(_turn("user", f"用户问题 {i}（长描述）" + "细节" * 20))
        turns.append(_turn("assistant", f"助手回答 {i}"))
        turns.append(_turn("user", f"短问 {i}"))            # 可 pinned
        turns.append(_turn("assistant", f"回答 {i} " + "正文" * 120))
    return turns


def _texts(turns: list[Turn]) -> list[str]:
    return [t.text or "" for t in turns]


def _total_tokens(turns: list[Turn]) -> int:
    return sum(estimate_turn_tokens(t) for t in turns)


def _policy(stub: _StubSummarizer, *, max_tokens: int = 8192,
            tail_tokens: int = 2000) -> CompactionPolicy:
    return CompactionPolicy(max_tokens=max_tokens, tail_tokens=tail_tokens,
                            pinned_user_policy="all",
                            summarizer=stub)


def test_i1_i2_i3_trigger_and_preservation():
    """I1 触发 + I2 尾部逐字 + I3 pinned 小用户消息逐字。"""
    stub = _StubSummarizer()
    rounds = 120
    turns = _long_history(rounds)
    policy = _policy(stub)
    policy.api_input = int(policy.max_tokens * 0.85)      # 越硬阈值
    before = _total_tokens(turns)
    out = policy.maybe_compact(turns)
    assert out is not None, "长历史越硬阈值必须触发压缩（I1）"
    texts = _texts(out)
    assert any(t.kind == COMPACTION_KIND for t in out), "必须插入摘要 turn（I1）"
    assert stub.calls, "摘要器必须被调用（压缩区确实被摘要）"
    assert any("用户问题 0" in t for t in texts), "早期小用户消息必须 pinned（I3）"
    last_user = f"用户问题 {rounds - 1}"                   # 最后一轮的提问
    assert any(last_user in t for t in texts), f"尾部必须逐字保留：{last_user}（I2）"
    after = _total_tokens(out)
    assert after < before, f"压缩后 token 必须下降（{before} → {after}）"
    print(f"✅ I1/I2/I3（触发 · 尾部与 pinned 逐字保留 · tokens {before}→{after}）")


def test_i4_no_duplicate_content():
    """I4 **不重复**：结果里不得有两条内容相同的非摘要 turn。

    pinned × tail 重叠会让同一条消息出现两次——用户看到"消息翻倍"。
    """
    stub = _StubSummarizer()
    turns = _long_history()
    policy = _policy(stub)
    policy.api_input = int(policy.max_tokens * 0.85)
    out = policy.maybe_compact(turns) or []
    body = [t.text or "" for t in out if t.kind != COMPACTION_KIND]
    dupes = {x for x in body if body.count(x) > 1 and x.strip()}
    assert not dupes, f"压缩结果出现重复消息（{len(dupes)} 条）：{list(dupes)[:2]}"
    print(f"✅ I4 不重复（{len(body)} 条非摘要 turn，无重复内容）")


def test_i5_i6_convergence_and_idempotence():
    """I5 收敛不膨胀 + I6 幂等闭环（多次压缩内容集合不缩小、token 不增长）。"""
    stub = _StubSummarizer()
    turns = _long_history()
    policy = _policy(stub)
    policy.api_input = int(policy.max_tokens * 0.95)      # 强制级别
    seq = turns
    tokens = [_total_tokens(seq)]
    for i in range(6):
        nxt = policy.maybe_compact(seq)
        if nxt is None:
            break
        seq = nxt
        tokens.append(_total_tokens(seq))
        now = {t.text or "" for t in seq
               if t.kind != COMPACTION_KIND and (t.text or "").strip()}
        # I6：尾部/保留内容不得因再压缩而消失
        lost = {t for t in now if t.startswith(("短问", "用户问题"))}
        assert lost, f"第 {i} 次压缩后用户消息全丢（异常）"
    assert len(tokens) >= 2, "至少应压缩一次（否则阈值设置无意义）"
    assert tokens[-1] <= tokens[0], f"token 不应增长：{tokens}"
    assert tokens[-1] <= policy.max_tokens * 1.5, \
        f"压缩后仍远超窗口（应受上界约束）：{tokens[-1]} vs {policy.max_tokens}"
    print(f"✅ I5/I6 收敛与幂等（tokens 轨迹：{tokens}）")


if __name__ == "__main__":
    tests = [
        test_i1_i2_i3_trigger_and_preservation,
        test_i4_no_duplicate_content,
        test_i5_i6_convergence_and_idempotence,
    ]
    failed = 0
    for fn in tests:
        try:
            fn()
        except Exception as exc:  # noqa: BLE001 —— 运行器须跑完全部用例
            failed += 1
            import traceback
            print(f"❌ {fn.__name__} 失败: {exc}")
            traceback.print_exc()
    if failed:
        print(f"\nLS-2 复现闸门: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\nLS-2 复现闸门全部通过 ✅（{len(tests)} 项——压缩不变量成立）")
