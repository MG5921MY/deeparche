"""成本计算与显示行为测试（2026-08-17 新建——in 显示修正回归锁定）。

覆盖：
1. format_summary：in 显示 = input_tokens（API 原值含缓存——不重复计算
   cached——此前 prompt_tokens 属性双计虚高约 2 倍）
2. context_window 显示：ctx N/M (x%) + >80% ⚠ 预警
3. estimate 价格公式正确性（缓存分价/回退逻辑）
"""

import os
import sys
from pathlib import Path

code_dir = Path(__file__).parent.parent.parent
sys.path.insert(0, str(code_dir))
from deeparche.tests._test_bootstrap import setup_stdout  # 任务E单源

from deeparche.core.types import Usage  # noqa: E402
from deeparche.llm.pricing import (  # noqa: E402
    CostTracker, ModelPricing, Money, PricingSnapshot,
)


def test_format_summary_in_no_double_count():
    """in 显示修正（2026-08-17）：input_tokens 已含缓存——不重复计算。

    背景：format_summary 此前用 t.prompt_tokens（= input + cache_read）
    ——input_tokens 是 API prompt_tokens 原值（含缓存）——cached 双计
    显示虚高（实测 1707037 虚高，真实 878493）。
    """
    tracker = CostTracker(pricing=ModelPricing.mimo())
    tracker.add(Usage(input_tokens=1000, output_tokens=100,
                      cache_read_tokens=800, cache_miss_tokens=200))
    s = tracker.format_summary()
    assert "输入统计   API 总输入 1K（未缓存 200 · 缓存重读 800）" in s, \
        f"累计 in 应为 API 原值（含缓存）: {s}"
    assert "1.8K" not in s, f"不应双计 cached: {s}"
    assert "输入 Token 未缓存 200 / 总输入 1K · 命中率 80.0%" in s, \
        f"本轮口径: {s}"
    assert "[上下文状态]" not in s, f"无窗口不显示上下文: {s}"
    print("✅ in 显示修正（1000 in——不双计 cached）")


def test_format_summary_context_window():
    """上下文占用显示（2026-08-17）：ctx N/M (x%) + >80% ⚠ 预警。"""
    tracker = CostTracker(pricing=ModelPricing.mimo())
    tracker.add(Usage(input_tokens=8500, output_tokens=100,
                      cache_read_tokens=8000, cache_miss_tokens=500),
                last_call=Usage(input_tokens=8500, output_tokens=100,
                                cache_read_tokens=8000, cache_miss_tokens=500))
    # 正常占比
    s = tracker.format_summary(context_window=10000)
    assert "[上下文状态]" in s, f"ctx 显示: {s}"
    assert "窗口占用   8.5K / 10K (85.0%) ⚠" in s, f"ctx 显示: {s}"
    assert "⚠" in s, ">80% 应预警（硬压缩阈值）"
    # 低占比无预警
    tracker2 = CostTracker(pricing=ModelPricing.mimo())
    tracker2.add(Usage(input_tokens=1500, output_tokens=100,
                       cache_read_tokens=1000, cache_miss_tokens=500),
                 last_call=Usage(input_tokens=1500, output_tokens=100,
                                 cache_read_tokens=1000, cache_miss_tokens=500))
    s2 = tracker2.format_summary(context_window=10000)
    assert "窗口占用   1.5K / 10K (15.0%)" in s2 and "⚠" not in s2, \
        f"低占比: {s2}"
    # 不传窗口 → 无上下文行
    s3 = tracker.format_summary()
    assert "[上下文状态]" not in s3, f"无窗口不显示上下文: {s3}"
    # 无 per_turn → 无上下文行（不崩溃）
    s4 = CostTracker(pricing=ModelPricing.mimo()).format_summary(context_window=10000)
    assert "[上下文状态]" not in s4, f"空 tracker 无上下文: {s4}"
    print("✅ 上下文占用显示（ctx N/M + 预警 + 兼容三态）")


def test_estimate_price_formula():
    """价格公式正确性：缓存分价 + 未命中回退 + reasoning 计费。"""
    p = ModelPricing(input_price=0.27, output_price=1.1,
                     reasoning_price=1.1, cache_read_price=0.07)
    # 缓存数据齐全：output_tokens 已含 reasoning（50 非推理 + 50 推理）
    # hit×0.07 + miss×0.27 + 非推理×1.1 + 推理×1.1
    u = Usage(input_tokens=1000, output_tokens=100, reasoning_tokens=50,
              cache_read_tokens=800, cache_miss_tokens=200)
    expected = (800 * 0.07 + 200 * 0.27 + 50 * 1.1 + 50 * 1.1) / 1_000_000
    assert abs(p.estimate(u) - expected) < 1e-12, \
        f"{p.estimate(u)} != {expected}"
    # 推理替代价 ≠ 输出价：非推理 50×1.1 + 推理 50×2.2（不是叠加 150×价）
    p_reason = ModelPricing(input_price=0.27, output_price=1.1,
                            reasoning_price=2.2, cache_read_price=0.07)
    expected_reason = (800 * 0.07 + 200 * 0.27 + 50 * 1.1 + 50 * 2.2) / 1_000_000
    assert abs(p_reason.estimate(u) - expected_reason) < 1e-12, \
        f"{p_reason.estimate(u)} != {expected_reason}"
    # reasoning_price 未配置（0）⇒ 回退 output 价，不意外免费
    p_fallback = ModelPricing(input_price=0.27, output_price=1.1,
                              cache_read_price=0.07)
    expected_fallback = (800 * 0.07 + 200 * 0.27 + 100 * 1.1) / 1_000_000
    assert abs(p_fallback.estimate(u) - expected_fallback) < 1e-12, \
        f"{p_fallback.estimate(u)} != {expected_fallback}"
    # 无缓存数据回退：input 全部按未命中
    u2 = Usage(input_tokens=500, output_tokens=10)
    expected2 = (500 * 0.27 + 10 * 1.1) / 1_000_000
    assert abs(p.estimate(u2) - expected2) < 1e-12
    # 命中但无 miss：input > hit → miss = input - hit
    u3 = Usage(input_tokens=900, output_tokens=10, cache_read_tokens=800)
    expected3 = (800 * 0.07 + 100 * 0.27 + 10 * 1.1) / 1_000_000
    assert abs(p.estimate(u3) - expected3) < 1e-12
    print("✅ 价格公式（缓存分价/回退/reasoning）")


def test_usage_consistency():
    """Usage 恒等校验（2026-08-17——API 异常检测）。

    背景：input_tokens = API prompt_tokens 原值（含缓存）——正常应等于
    cached + miss；不恒等 = API 字段变化/解析错误（显示 ⚠ usage-异常）。
    """
    from deeparche.core.types import Usage as U
    # 恒等 → True
    assert U(input_tokens=1000, cache_read_tokens=800,
             cache_miss_tokens=200).is_consistent()
    # 不恒等 → False（API 字段异常）
    assert not U(input_tokens=1000, cache_read_tokens=800,
                 cache_miss_tokens=150).is_consistent()
    # 估算轮 → True（跳过——估算仅兜底）
    assert U(input_tokens=1000, cache_read_tokens=0, cache_miss_tokens=0,
             estimated=True).is_consistent()
    # 无缓存数据 → True（回退语义——不算异常）
    assert U(input_tokens=500).is_consistent()
    # CostTracker 聚合：任一 add 不恒等 → format_summary 显示 ⚠
    tracker = CostTracker(pricing=ModelPricing.mimo())
    tracker.add(U(input_tokens=1000, cache_read_tokens=800,
                  cache_miss_tokens=150))
    assert "⚠ usage-异常" in tracker.format_summary()
    print("✅ 恒等校验（恒等/异常/估算轮/无缓存四态 + 聚合显示）")


def test_tok_s_display():
    """tok/s 显示（2026-08-17——生成阶段口径：elapsed 传入时显示）。"""
    tracker = CostTracker(pricing=ModelPricing.mimo())
    tracker.add(Usage(input_tokens=100, output_tokens=50,
                      cache_read_tokens=0, cache_miss_tokens=100),
                elapsed=2.0)
    s = tracker.format_summary()
    assert "25 tok/s" in s, f"elapsed=2.0 out=50 → 25 tok/s: {s}"
    # 无 elapsed（0）→ 不显示 tok/s
    tracker2 = CostTracker(pricing=ModelPricing.mimo())
    tracker2.add(Usage(input_tokens=100, output_tokens=50))
    assert "tok/s" not in tracker2.format_summary()
    print("✅ tok/s 显示（elapsed 传入显示 / 无 elapsed 隐藏）")


def test_claude_semantics():
    """claude 语义（2026-08-17 D1 修复——adapter 统一总输入口径）。

    背景：Anthropic input_tokens 不含缓存（独立字段——协议审计文档/
    SDK 源码/经验文件三处确认）。adapter 修复后：
    - Usage.input_tokens = API.input + cache_read + cache_creation（总输入）
    - Usage.cache_miss_tokens = API.input + cache_creation（creation 归入 miss）
    - Usage.cache_write_tokens = cache_creation（写缓存档分列——2026-10-02 预留：
      miss 子集；无 cache_write_price 时按 input_price 计 ⇒ 总价与合并计法一致）
    恒等校验 input == read + miss 成立；缓存命中轮输入价格不低估。
    本测试锁定 adapter 解析行为（四态：纯 miss/命中/创建/null 字段）。
    """
    from types import SimpleNamespace

    from deeparche.llm.adapter import ProtocolAdapter

    class FakeResp:
        def __init__(self, input_tokens, cache_read=None, cache_creation=None):
            self.usage = SimpleNamespace(
                input_tokens=input_tokens,
                output_tokens=10,
                cache_read_input_tokens=cache_read,
                cache_creation_input_tokens=cache_creation,
                output_tokens_details=None,
            )
            self.content = []
            self.stop_reason = "end_turn"

    class FakeClient:
        """仅暴露 _chat_claude 所需的 client.messages.create。"""

        def __init__(self, resp):
            self._resp = resp

        @property
        def messages(self):
            class _Messages:
                def __init__(self, resp):
                    self._resp = resp

                def create(self, **kw):
                    return self._resp

            return _Messages(self._resp)

    def parse_with(resp):
        a = ProtocolAdapter(protocol="claude", base_url="x")
        a._sdk = lambda: FakeClient(resp)  # 绕过 SDK 构造（解析逻辑为目标）
        content, calls, usage, reasoning, fr = a.chat([], None)
        return usage

    # 1. 纯 miss（无缓存）
    u1 = parse_with(FakeResp(input_tokens=100))
    assert u1.input_tokens == 100 and u1.cache_miss_tokens == 100, u1
    assert u1.cache_read_tokens == 0
    # 2. 有缓存命中：input = 100+25+0=125；miss = 100
    u2 = parse_with(FakeResp(input_tokens=100, cache_read=25))
    assert u2.input_tokens == 125 and u2.cache_read_tokens == 25, u2
    assert u2.cache_miss_tokens == 100, u2
    assert u2.is_consistent(), "恒等：125 == 25 + 100"
    # 3. 有缓存创建：input = 100+25+10=135；miss = 100+10=110
    u3 = parse_with(FakeResp(input_tokens=100, cache_read=25,
                             cache_creation=10))
    assert u3.input_tokens == 135 and u3.cache_miss_tokens == 110, u3
    assert u3.cache_write_tokens == 10, u3   # 写缓存档分列（miss 子集）
    assert u3.is_consistent(), "恒等：135 == 25 + 110"
    # 4. null 字段（mimo claude 端点案例——经验第 6 条）：or 0 兜底
    u4 = parse_with(FakeResp(input_tokens=100, cache_read=None,
                             cache_creation=None))
    assert u4.input_tokens == 100 and u4.cache_miss_tokens == 100, u4
    assert u4.cache_read_tokens == 0
    print("✅ claude 语义（总输入口径/creation 归入 miss/恒等/null 兜底四态）")


def test_ctx_single_call_sample():
    """ctx 单次调用取样（2026-08-17 修正——真实请求大小 vs 累计假象）。

    背景：ctx 此前用 total（该轮所有工具循环调用的 input 之和——12 次
    调用累加 12 倍：ctx 918K 假象；单次请求真实 ~7.6 万）。修正：loop
    的 done extra.last_call_usage 透传单次 usage——ctx 显示单次。
    2026-08-23（口径分离）：**本轮 new/out 改回累计**（turn_usage——
    消耗量语义）——ctx 保持单次（占用语义）——各归其位。
    """
    tracker = CostTracker(pricing=ModelPricing.mimo())
    # 累计（loop 的 total_usage——本轮多次调用之和）+ 单次（最后调用）
    lc = Usage(input_tokens=5000, output_tokens=100,
               cache_read_tokens=4000, cache_miss_tokens=1000)
    tracker.add(Usage(input_tokens=12000, output_tokens=300,
                      cache_read_tokens=10000, cache_miss_tokens=2000),
                elapsed=2.0, last_call=lc)
    s = tracker.format_summary(context_window=10000)
    assert "窗口占用   5K / 10K (50.0%)" in s, \
        f"ctx 应取单次 5000 而非累计 12000: {s}"
    assert "输入 Token 未缓存 2K / 总输入 12K · 命中率 83.3%" in s, \
        f"本轮应累计（消耗量语义——12K 轮的 new=2000/out=300）: {s}"
    assert "输入统计   API 总输入 12K（未缓存 2K · 缓存重读 10K）" in s, \
        f"累计应保持累计: {s}"
    # 无单次数据（last_call 未传）→ 上下文行不显示（明确——不做猜测回退）
    tracker2 = CostTracker(pricing=ModelPricing.mimo())
    tracker2.add(Usage(input_tokens=3000, output_tokens=50,
                       cache_read_tokens=2000, cache_miss_tokens=1000))
    s2 = tracker2.format_summary(context_window=10000)
    assert "输入 Token 未缓存 1K / 总输入 3K" in s2, \
        f"本轮仍显示（turn_usage）: {s2}"
    assert "[上下文状态]" not in s2, f"无单次数据不显示上下文: {s2}"
    print("✅ ctx 单次调用取样（单次优先/本轮累计/累计保持/无数据不显示）")


def test_turn_cumulative_display():
    """本轮累计显示（2026-08-23 口径分离修复——多工具轮场景）。

    一轮 3 次 LLM 调用（两次工具循环 + 最终回复）：
    - add 的 usage = loop total_usage（3 次调用之和——累计）
    - last_call = 最后一次调用单次（ctx 用）
    - elapsed = 本轮累计生成耗时（loop 透传 turn_elapsed）
    断言：本轮段 = 累计（3 次之和）；tok/s = 累计 out / 累计耗时（本轮
    平均）；ctx = 单次（真实请求大小）。
    """
    tracker = CostTracker(pricing=ModelPricing.mimo())
    # 单次调用（最后一次——ctx 口径）
    last_single = Usage(input_tokens=5000, output_tokens=60,
                        cache_read_tokens=4200, cache_miss_tokens=800)
    # 本轮累计：3 次调用之和（如 1800+1600+800 new / 100+120+60 out）
    turn_total = Usage(input_tokens=15000, output_tokens=280,
                       cache_read_tokens=11400, cache_miss_tokens=3600)
    tracker.add(turn_total, elapsed=4.0, last_call=last_single)
    s = tracker.format_summary(context_window=10000)
    # 本轮 = 累计（3600 new / 280 out——3 次调用消耗之和）
    assert "输入 Token 未缓存 3.6K / 总输入 15K · 命中率 76.0%" in s, \
        f"本轮应累计: {s}"
    # tok/s = 280 / 4.0 = 70（累计平均速度——非最后一次 60/4=15）
    assert "70 tok/s" in s, f"tok/s 应累计平均: {s}"
    # ctx = 单次（5000——真实请求大小——非 15000 累计假象）
    assert "窗口占用   5K / 10K (50.0%)" in s, f"ctx 应单次: {s}"
    # 累计 = total（15K in / 280 out）
    assert ("输入统计   API 总输入 15K（未缓存 3.6K · 缓存重读 11.4K）"
            in s), f"累计保持: {s}"
    # 单调用轮：累计 == 单次——显示不变（向后一致）
    tracker2 = CostTracker(pricing=ModelPricing.mimo())
    tracker2.add(Usage(input_tokens=1000, output_tokens=50,
                       cache_read_tokens=900, cache_miss_tokens=100),
                 elapsed=2.0, last_call=Usage(input_tokens=1000, output_tokens=50,
                                              cache_read_tokens=900,
                                              cache_miss_tokens=100))
    s2 = tracker2.format_summary()
    assert "输入 Token 未缓存 100 / 总输入 1K · 命中率 90.0%" in s2, \
        f"单调用轮显示不变: {s2}"
    print("✅ 本轮累计显示（累计 new/out/平均 tok-s + ctx 单次 + 单调用轮不变）")


def test_multimodal_ctx_display():
    """多模态占用显示（2026-08-17 A2——必要功能）。

    仅多模态模型（multimodal=True）显示 图/音/视 实计（单次口径——
    last_call_usage）；纯文本模型（multimodal=False）不显示零值段。
    """
    tracker = CostTracker(pricing=ModelPricing.mimo())
    lc = Usage(input_tokens=5000, output_tokens=100,
               cache_read_tokens=4000, cache_miss_tokens=1000,
               image_tokens=2080, audio_tokens=312, video_tokens=0)
    tracker.add(Usage(input_tokens=5000, output_tokens=100,
                      cache_read_tokens=4000, cache_miss_tokens=1000,
                      image_tokens=2080, audio_tokens=312),
                last_call=lc)
    # 多模态模型：图+音显示、视零值省略
    s = tracker.format_summary(context_window=10000, multimodal=True)
    assert "窗口占用   5K / 10K (50.0%)" in s, f"多模态占用应显示: {s}"
    assert "图2.1K" in s and "音312" in s, f"多模态明细应显示: {s}"
    assert "视" not in s, f"零值视频应省略: {s}"
    # 纯文本模型：不显示多模态段
    s2 = tracker.format_summary(context_window=10000, multimodal=False)
    assert "图" not in s2 and "音" not in s2, f"纯文本不显示: {s2}"
    assert "窗口占用   5K / 10K (50.0%)" in s2, s2
    print("✅ 多模态占用显示（图/音实计 + 零值省略 + 纯文本不显示）")


def test_format_summary_last_call_mode():
    """命令后模式（2026-08-17 用户纠正）：/sessions resume /revert /revert undo
    /new /fork 重建对话后打印——"本轮/ctx"从**当前会话落盘 tokens 读取**
    （last_call 参数），有数据必打印（与 REPL 同口径实计）。
    2026-08-23（口径分离）：last_call = 落盘**累计**（tokens——本轮消耗
    量）；last_single = 落盘**单次**（tokens_last——ctx 真实请求大小）。

    场景：tracker 的 last_call_usage 是"上一会话/上一轮"的残留——命令后
    传入本会话最后一条落盘 tokens 的 usage——本轮/ctx/多模态全部以它为
    准（revert 回退 = 回退点之前那一轮；new 空会话 = None → 无本轮段）。
    """
    tracker = CostTracker(pricing=ModelPricing.mimo())
    # 模拟 REPL 上一轮调用（残留：last_call_usage = 86 out/23.3K in）
    tracker.add(Usage(input_tokens=23300, output_tokens=86,
                      cache_read_tokens=23000, cache_miss_tokens=300),
                last_call=Usage(input_tokens=23300, output_tokens=86,
                                cache_read_tokens=23000, cache_miss_tokens=300),
                elapsed=5.0)
    # /revert 回退后：会话最后落盘 tokens（累计）= 回退点之前那一轮（41 out）
    reverted = Usage(input_tokens=7700, output_tokens=41,
                     cache_read_tokens=7600, cache_miss_tokens=100,
                     image_tokens=0, audio_tokens=0, video_tokens=0)
    s = tracker.format_summary(context_window=1000000,
                               multimodal=False, last_call=reverted)
    assert "输入 Token 未缓存 100 / 总输入 7.7K · 命中率 98.7%" in s, \
        f"本轮应来自落盘 tokens: {s}"
    assert "未缓存 300 / 总输入 23.3K" not in s, f"不得残留上一轮: {s}"
    # 无 last_single（落盘无单次快照）→ 上下文行不显示（明确——不做近似）
    assert "[上下文状态]" not in s, f"无 last_single 不显示上下文: {s}"
    assert ("输入统计   API 总输入 23.3K（未缓存 300 · 缓存重读 23K）"
            in s), f"累计保持 total 历史: {s}"
    # 2026-08-23：有 last_single（落盘 tokens_last）→ 上下文用单次
    single = Usage(input_tokens=4100, output_tokens=41,
                   cache_read_tokens=4000, cache_miss_tokens=100)
    s1 = tracker.format_summary(context_window=1000000,
                                multimodal=False, last_call=reverted,
                                last_single=single)
    assert "窗口占用   4.1K / 1.0M (0.4%)" in s1, f"ctx 应取单次: {s1}"
    assert "输入 Token 未缓存 100 / 总输入 7.7K" in s1, \
        f"本轮仍为落盘累计: {s1}"
    # /new 空会话：last_call=None → 无本轮段（其余照常）
    s2 = tracker.format_summary(context_window=1000000,
                                multimodal=False, last_call=None)
    assert "[本轮消耗]" not in s2, f"空会话无本轮段: {s2}"
    assert "[全局累计]" in s2 and "API 总输入 23.3K" in s2, s2
    # 落盘 tokens 含多模态时命令后同样显示（与 REPL 同口径——ctx 用单次）
    mm = Usage(input_tokens=5000, output_tokens=100,
               cache_read_tokens=4000, cache_miss_tokens=1000,
               image_tokens=2080)
    mm_single = Usage(input_tokens=5000, output_tokens=100,
                      cache_read_tokens=4000, cache_miss_tokens=1000,
                      image_tokens=2080)
    s3 = tracker.format_summary(context_window=10000, multimodal=True,
                                last_call=mm, last_single=mm_single)
    assert "输入 Token 未缓存 1K / 总输入 5K · 命中率 80.0%" in s3, s3
    assert "图2.1K" in s3, f"命令后多模态应显示: {s3}"
    print("✅ 命令后模式（last_call 落盘累计/last_single 单次——本轮/ctx/多模态实计）")


def test_price_overrides_deepseek_schedule():
    """条件覆盖（2026-09-11 v2）：DeepSeek 峰谷官方规则求值。

    官方：高峰 = 周一至周五 01:00-04:00 与 06:00-10:00（UTC），其余空闲；
    空闲价 = 高峰价之半。锁定：边界（start 含/end 不含）、周末全天空闲、
    部分覆盖继承、多条命中后覆盖。
    """
    from datetime import datetime, timezone

    from deeparche.llm.pricing import PriceOverride

    p = ModelPricing(
        input_price=4.5, cache_read_price=0.15, output_price=13.5,
        reasoning_price=13.5, offset="+00:00",
        overrides=(
            PriceOverride(time_start="01:00", time_end="04:00",
                          days=(1, 2, 3, 4, 5),
                          input_price=9.0, cache_read_price=0.30,
                          output_price=27.0, reasoning_price=27.0),
            PriceOverride(time_start="06:00", time_end="10:00",
                          days=(1, 2, 3, 4, 5),
                          input_price=9.0, cache_read_price=0.30,
                          output_price=27.0, reasoning_price=27.0),
        ))

    def ts(y, mo, d, h, mi=0):
        return datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp()

    assert p.rates_at(ts(2026, 9, 14, 1, 30))["input"] == 9.0   # 周一高峰 1
    assert p.rates_at(ts(2026, 9, 14, 1))["input"] == 9.0      # start 含
    assert p.rates_at(ts(2026, 9, 14, 4))["input"] == 4.5      # end 不含
    assert p.rates_at(ts(2026, 9, 14, 5))["input"] == 4.5      # 窗口间空
    assert p.rates_at(ts(2026, 9, 14, 7))["input"] == 9.0      # 高峰 2
    assert p.rates_at(ts(2026, 9, 14, 10))["input"] == 4.5     # end 不含
    assert p.rates_at(ts(2026, 9, 12, 2))["input"] == 4.5      # 周六全天空闲
    # 部分覆盖继承（只改 input——其余保持基础价目）
    p2 = ModelPricing(input_price=1.0, output_price=2.0,
                      reasoning_price=2.0, cache_read_price=0.1,
                      overrides=(PriceOverride(days=(6, 7), input_price=0.5),))
    r = p2.rates_at(ts(2026, 9, 12, 12))
    assert r["input"] == 0.5 and r["output"] == 2.0 and r["cache"] == 0.1
    # 多条命中：后声明覆盖（分层）
    p3 = ModelPricing(input_price=1.0, output_price=2.0,
                      reasoning_price=2.0, cache_read_price=0.1,
                      overrides=(
                          PriceOverride(time_start="00:00", time_end="12:00",
                                        input_price=0.8),
                          PriceOverride(days=(6, 7), input_price=0.4),
                      ))
    assert p3.rates_at(ts(2026, 9, 12, 6))["input"] == 0.4  # 周六命中两条——后者
    assert p3.rates_at(ts(2026, 9, 14, 6))["input"] == 0.8  # 周一仅第一条
    # 金额核对（1M in + 1M out：高峰 36 / 空闲 18）
    u = Usage(input_tokens=1_000_000, output_tokens=1_000_000)
    assert abs(p.estimate(u, ts(2026, 9, 14, 2)) - 36.0) < 1e-9
    assert abs(p.estimate(u, ts(2026, 9, 14, 5)) - 18.0) < 1e-9
    print("✅ 条件覆盖求值（峰谷边界/周末/部分继承/多条后覆盖/金额）")


def test_cost_tiers_by_context_size():
    """多轨规模档（2026-10-11）：ctx_over 按**本次调用** input_tokens 选档。

    语义（用户裁定）：整单换档（step）——命中最高档 ⇒ 整档生效；
    判据 = input_tokens（含缓存命中）；阈值**严格大于**；无 usage 上下文
    （rates_at——目录 `now` 渲染）⇒ 规模档不命中（返回基础档，不猜）。
    另锁线性等价（无 ctx_over 时逐次 == 一次）——逐 step 算钱的前提。
    """
    from deeparche.llm.pricing import PriceOverride, RateContext

    base = ModelPricing(input_price=3.0, output_price=15.0, reasoning_price=15.0,
                        cache_read_price=0.3, cache_write_price=3.75)
    t1 = PriceOverride(ctx_over=100_000, input_price=2.0, output_price=10.0,
                       reasoning_price=10.0, cache_read_price=0.2,
                       cache_write_price=2.5)
    t2 = PriceOverride(ctx_over=200_000, input_price=6.0, output_price=30.0,
                       reasoning_price=30.0, cache_read_price=0.6,
                       cache_write_price=7.5)
    p = ModelPricing(input_price=1.0, output_price=5.0, reasoning_price=5.0,
                     cache_read_price=0.1, cache_write_price=1.25,
                     overrides=(t1, t2))

    def u(n):
        return Usage(input_tokens=n, cache_miss_tokens=n, output_tokens=1_000)

    # 三档选择（声明序后者胜 = 最高命中档）
    assert p.rates_for(RateContext(usage=u(50_000)))["input"] == 1.0    # 基础档
    assert p.rates_for(RateContext(usage=u(150_000)))["input"] == 2.0   # 档 1
    assert p.rates_for(RateContext(usage=u(250_000)))["input"] == 6.0   # 档 2（最高）
    # 阈值严格大于（等于不命中）
    assert p.rates_for(RateContext(usage=u(100_000)))["input"] == 1.0
    assert p.rates_for(RateContext(usage=u(200_000)))["input"] == 2.0
    # 整档：5 项全换（不是混合档）
    r = p.rates_for(RateContext(usage=u(250_000)))
    assert (r["input"], r["output"], r["reasoning"], r["cache"],
            r["cache_write"]) == (6.0, 30.0, 30.0, 0.6, 7.5), r
    # 金额（250K in + 1K out 全按高档）
    assert abs(p.estimate(u(250_000))
               - (250_000 * 6.0 + 1_000 * 30.0) / 1e6) < 1e-12
    # 无 usage 上下文 ⇒ 规模档不命中（目录 now 只反映时间维度）
    assert p.rates_at(1_700_000_000)["input"] == 1.0
    assert p.rates_for(None)["input"] == 1.0
    # 规模 × 时段可组合（AND）——**必须自带时间上下文**：`rates_for` 在 `ctx.at`
    # 为 None 时取**当前时刻**（产品正确行为：运行时按当下计价），故断言若不带 at
    # 会随运行日变化（2026-10-12 实测：周一必失败、周末通过）。这里固定两个已验证
    # 日期（周六/周一——与上方 schedule 测试同一组日期），把 AND 的两侧都锁住。
    from datetime import datetime, timezone

    def ts(y, mo, d, h, mi=0):
        return datetime(y, mo, d, h, mi, tzinfo=timezone.utc).timestamp()

    combo = ModelPricing(
        input_price=1.0, output_price=5.0,
        overrides=(PriceOverride(ctx_over=100_000, input_price=2.0,
                                 output_price=10.0),
                   PriceOverride(days=(1, 2, 3, 4, 5), input_price=9.0,
                                 output_price=45.0)))
    # 周六（2026-09-12）：规模档命中、星期档不命中 ⇒ 2.0
    assert combo.rates_for(RateContext(at=ts(2026, 9, 12, 12),
                                       usage=u(150_000)))["input"] == 2.0
    # 周一（2026-09-14）：两条都命中 ⇒ 声明序后者胜 ⇒ 9.0（AND + 后者胜）
    assert combo.rates_for(RateContext(at=ts(2026, 9, 14, 12),
                                       usage=u(150_000)))["input"] == 9.0
    # 线性等价（无 ctx_over ⇒ 逐次算价 == 一次算价——逐 step 接线的正确性前提）
    a, b = u(40_000), u(40_000)
    acc = Usage()
    acc.add(a)
    acc.add(b)
    assert abs((base.estimate(a) + base.estimate(b)) - base.estimate(acc)) < 1e-15
    # 分档下不等价（两次 150K 均不跨档、累计 300K 跨档 ⇒ 一次算价虚高）
    c1, c2 = u(150_000), u(150_000)
    acc2 = Usage()
    acc2.add(c1)
    acc2.add(c2)
    assert p.estimate(acc2) > (p.estimate(c1) + p.estimate(c2))
    print("✅ 多轨规模档（三档/严格大于/整档换价/无用量不命中/组合/线性等价）")


def test_cost_tracker_per_step_pricing():
    """逐 step 算钱（2026-10-11 多轨计费）：分档下与"累计一次算价"分叉。

    steps 在场 ⇒ 逐次算钱求和（非线性定价的正确口径）；无 steps ⇒ 回退
    累计一次算价（既有行为）。**线性定价下两条路径数学等价** ⇒ 本改动
    对未配档位的配置零影响。
    """
    from deeparche.llm.pricing import PriceOverride

    p = ModelPricing(
        input_price=3.0, output_price=15.0, reasoning_price=15.0,
        cache_read_price=0.3, cache_write_price=3.75,
        overrides=(PriceOverride(ctx_over=200_000, input_price=6.0,
                                 output_price=30.0, reasoning_price=30.0,
                                 cache_read_price=0.6, cache_write_price=7.5),))

    def u(n, o=1_000):
        return Usage(input_tokens=n, cache_miss_tokens=n, output_tokens=o)

    s1, s2 = u(150_000), u(150_000)
    total = Usage()
    total.add(s1)
    total.add(s2)          # 累计 300K ⇒ 跨档（单次 150K 均不跨）

    # 无 steps：累计一次算价 ⇒ 误入高档（虚高）
    a = CostTracker(pricing=p)
    a.add(total, at=1.0)
    assert abs(a.total_cost - (300_000 * 6.0 + 2_000 * 30.0) / 1e6) < 1e-12
    # 有 steps：逐次算钱 ⇒ 两次都在基础档（正确口径）
    b = CostTracker(pricing=p)
    b.add(total, at=1.0, steps=[s1, s2])
    assert abs(b.total_cost - (300_000 * 3.0 + 2_000 * 15.0) / 1e6) < 1e-12
    assert b.total_cost < a.total_cost, "逐次口径必须低于累计口径（不虚高）"
    # 线性定价：两条路径等价（既有行为逐字节不变）
    lin = ModelPricing(input_price=3.0, output_price=15.0,
                       reasoning_price=15.0, cache_read_price=0.3)
    c, d = CostTracker(pricing=lin), CostTracker(pricing=lin)
    c.add(total, at=1.0)
    d.add(total, at=1.0, steps=[s1, s2])
    assert abs(c.total_cost - d.total_cost) < 1e-15, \
        f"线性定价下逐次/累计必须等价: {c.total_cost} vs {d.total_cost}"
    print("✅ 逐 step 算钱（分档分叉/线性等价/不虚高）")


def test_cost_tier_display():
    """档位展示（2026-10-11 多轨计费）：单价摘要 / 费用行档标注 / 报告规模档行。

    费用跳档必须**可解释**——否则用户看到金额涨数倍会以为算错。
    """
    from deeparche.llm.pricing import PriceOverride

    p = ModelPricing(
        input_price=3.0, output_price=15.0, reasoning_price=15.0,
        cache_read_price=0.3, cache_write_price=3.75, symbol="$",
        overrides=(PriceOverride(ctx_over=200_000, input_price=6.0,
                                 output_price=30.0, reasoning_price=30.0,
                                 cache_read_price=0.6,
                                 cache_write_price=7.5),))
    # 单价摘要含规模档（阈值 + 该档覆盖项）
    prices = p.fmt_prices()
    assert "规模档 >200K:" in prices and "input=$6.0" in prices, prices
    # 命中档 ⇒ 费用行带「档 >200K」
    big = Usage(input_tokens=250_000, cache_miss_tokens=250_000)
    t = CostTracker(pricing=p)
    t.add(big, at=1.0, last_call=big)
    assert "档 >200K" in t.format_summary(), t.format_summary()
    full = t.format_full()
    assert "规模档:" in full and "本次命中 >200K" in full, full
    # 未命中 ⇒ 基础档（无档标注 + 报告写未命中）
    small = Usage(input_tokens=50_000, cache_miss_tokens=50_000)
    t2 = CostTracker(pricing=p)
    t2.add(small, at=1.0, last_call=small)
    assert "档 >" not in t2.format_summary(), t2.format_summary()
    assert "本次未命中（基础档）" in t2.format_full(), t2.format_full()
    # 无档位 ⇒ 摘要不含「规模档」（既有展示不变）
    plain = ModelPricing(input_price=1.0, output_price=2.0)
    assert "规模档" not in plain.fmt_prices()
    print("✅ 档位展示（单价摘要/费用行档标注/报告规模档行/未命中与无档）")


def test_cost_snapshot_reprice_immunity():
    """成本快照（2026-09-11 v2）：记录时定价——历史永不重估。"""
    t = CostTracker(pricing=ModelPricing(input_price=1.0, output_price=1.0,
                                         reasoning_price=1.0,
                                         cache_read_price=1.0))
    t.add(Usage(input_tokens=1_000_000, output_tokens=0),
          at=1_700_000_000.0)
    assert abs(t.total_cost - 1.0) < 1e-9
    assert t.cost_recorded
    # 换 pricing（模拟 /model 切换）→ 历史不重估
    t.pricing = ModelPricing(input_price=100.0, output_price=100.0,
                             reasoning_price=100.0, cache_read_price=100.0)
    assert abs(t.total_cost - 1.0) < 1e-9, f"历史被重估: {t.total_cost}"
    s = t.format_summary()
    assert "$1.0000" in s, f"摘要应显示快照金额: {s}"
    # 旧数据（无快照）→ 明确"未记录"而非重估
    t2 = CostTracker(pricing=ModelPricing())
    t2.per_turn.append(Usage(input_tokens=1000, output_tokens=10))
    assert not t2.cost_recorded
    assert "成本未记录" in t2.format_summary()
    print("✅ 成本快照（记录时定价/换价不重估/旧数据未记录明确）")


def test_cost_snapshot_persistence():
    """成本快照持久化（2026-09-11 v2）：to_dict/from_dict 往返 + 旧数据容错。"""
    t = CostTracker(pricing=ModelPricing(input_price=3.0, output_price=6.0,
                                         reasoning_price=6.0,
                                         cache_read_price=0.03, symbol="¥"))
    t.add(Usage(input_tokens=1_000_000, output_tokens=1_000_000), at=1.0)
    data = t.to_dict()
    assert data["schema"] == 2
    assert "turn_costs" not in data, "schema=2 不得保留顶层 turn_costs"
    assert data["structured"]["turn_costs"][0]["total_by_unit"] == {
        "CNY": "9.00"}
    t2 = CostTracker.from_dict(data)
    assert t2.cost_recorded and abs(t2.total_cost - 9.0) < 1e-9
    assert t2.turn_count == 1
    assert t2.format_summary() == t.format_summary(), \
        "schema=2 恢复后展示行必须逐字一致"
    t3 = CostTracker.from_dict({"schema": 1,
                                "total": {"input_tokens": 5},
                                "per_turn": []})
    assert not t3.cost_recorded
    print("✅ 成本快照持久化（往返/旧数据容错）")


def test_cost_context_snapshot_resume():
    """2026-10-30：last_ctx_input/last_call_usage 持久化，resume 后保留。"""
    from deeparche.llm.pricing import CostTracker, ModelPricing

    pricing = ModelPricing(input_price=1.0, output_price=2.0,
                           reasoning_price=2.0, cache_read_price=0.1,
                           symbol="$")
    last = Usage(input_tokens=4321, output_tokens=210,
                 cache_read_tokens=3000, cache_miss_tokens=1321,
                 calls=1)
    tracker = CostTracker(pricing=pricing)
    tracker.add(Usage(input_tokens=9000, output_tokens=500),
                last_call=last, context_sample=True, at=1.0)
    snapshot = tracker.to_dict()
    assert snapshot["last_ctx_input"] == 4321, snapshot
    assert snapshot["last_call_usage"]["input_tokens"] == 4321
    assert snapshot["last_call_usage"]["cache_read_tokens"] == 3000

    resumed = CostTracker.from_dict(snapshot)
    assert resumed.last_ctx_input == 4321
    assert resumed.last_call_usage is not None
    assert resumed.last_call_usage.input_tokens == 4321
    assert abs(resumed.total_cost - tracker.total_cost) < 1e-12
    full = resumed.format_full(context_window=10000)
    assert "当前上下文" in full and "4,321" in full, full
    assert "43.2%" in full, full

    restored = CostTracker(pricing=pricing)
    restored.restore_from(snapshot)
    assert restored.last_ctx_input == 4321
    assert restored.last_call_usage is not None

    # 旧数据无字段：明确 0/None，不从 totals 猜上下文。
    old = CostTracker.from_dict({"total": {"input_tokens": 5},
                                 "per_turn": []})
    assert old.last_ctx_input == 0
    assert old.last_call_usage is None
    print("✅ CostTracker 上下文快照持久化/sessions resume 恢复/旧数据不猜测")


def test_context_sample_without_last_call_never_uses_total():
    """无 last_call 时不得把多调用轮 total 写成上下文占用。"""
    from deeparche.llm.pricing import CostTracker, ModelPricing

    tracker = CostTracker(pricing=ModelPricing.deepseek())
    tracker.add(Usage(input_tokens=368_300), context_sample=True, at=1.0)
    assert tracker.last_ctx_input == 0, tracker.last_ctx_input

    # 已有真值：后续异常轮无 last_call 不得覆盖
    tracker.last_ctx_input = 152_800
    tracker.add(Usage(input_tokens=368_300), context_sample=True, at=2.0)
    assert tracker.last_ctx_input == 152_800, tracker.last_ctx_input

    # 有 last_call 仍取单次
    tracker.add(Usage(input_tokens=368_300), context_sample=True,
                last_call=Usage(input_tokens=152_800), at=3.0)
    assert tracker.last_ctx_input == 152_800, tracker.last_ctx_input

    # 持久化往返保留真值，不保留 total
    snapshot = tracker.to_dict()
    resumed = CostTracker.from_dict(snapshot)
    assert resumed.last_ctx_input == 152_800, resumed.last_ctx_input
    print("✅ 无 last_call 不回退 total；有 last_call 用单次；持久化保真")


def test_unpriced_tokens_only():
    """A′5（2026-09-12）：未配置定价 = 只计 tokens 不计金额（显示明确标注）。"""
    from deeparche.llm.pricing import CostTracker, ModelPricing

    ct = CostTracker(pricing=ModelPricing.unpriced())
    ct.add(Usage(input_tokens=1000, output_tokens=100))
    assert ct.total.input_tokens == 1000, "tokens 仍应统计"
    assert ct.total_cost == 0.0, "未配置定价不得折算金额"
    s = ct.format_summary()
    assert "未配置定价（仅 tokens）" in s, s
    assert "$" not in s and "¥" not in s, s
    full = ct.format_full()
    assert "未配置定价（仅 tokens）" in full
    # 持久化往返：priced 标记保持
    ct2 = CostTracker.from_dict(ct.to_dict())
    assert ct2.pricing.priced is False
    # 缺 pricing 的旧数据 → tokens-only（不再静默 MiMo 汇率）
    ct3 = CostTracker.from_dict({"total": {"input_tokens": 5}, "per_turn": []})
    assert ct3.pricing.priced is False
    # 有价数据不受影响（旧数据无 priced 键 → 默认 True）
    priced = CostTracker.from_dict({"schema": 2,
                                    "pricing": {"symbol": "$",
                                                "input_price": 1.0}})
    assert priced.pricing.priced is True
    print("✅ 未配置定价 = tokens-only（金额 0 + 标注 + 往返/缺省/旧数据）")


def test_restore_from_keeps_identity():
    """原地恢复（2026-09-13 修复）：保持实例身份；恢复后继续累计；空数据=重置。"""
    from deeparche.llm.pricing import CostTracker, ModelPricing

    ct = CostTracker(pricing=ModelPricing.unpriced())
    ct.add(Usage(input_tokens=100, output_tokens=10), at=1.0)
    snapshot = ct.to_dict()
    ident = id(ct)
    ct.restore_from(snapshot)
    assert id(ct) == ident, "restore_from 不得更换实例（sink 绑定该实例）"
    assert ct.total.input_tokens == 100 and ct.total.output_tokens == 10
    ct.add(Usage(input_tokens=5, output_tokens=1), at=2.0)
    assert ct.total.input_tokens == 105, f"恢复后新用量应累计: {ct.total.input_tokens}"
    # 空数据 = 重置（/new 语义——清空历史、保留实例与定价）
    ct.restore_from({})
    assert ct.total.input_tokens == 0 and ct.turn_count == 0
    print("✅ 原地恢复（身份保持 + 恢复后累计 + 空数据重置）")


def test_cost_display_block_contract():
    """cost 展示 Block（2026-10-21）：分层口径 + API 请求计数。

    一轮 3 次调用（100/150/200 input，缓存 80/120/180，输出 10/20/30）：
    - [本轮消耗] 未缓存 70 / 总输入 450 · 命中率 84.4%（不是末次 90%）
    - [上下文状态] 200（末次单次）/ 窗口（只放占用，无缓存命中）
    - [全局累计] API 输入 450（重读 380 / 未缓存 70）· 全局命中 84.4%
    每个量都带维度标签（禁止裸数字）；无缓存字段按计价回退显示未缓存。
    """
    from deeparche.llm.pricing import CostTracker, ModelPricing

    calls = [
        Usage(input_tokens=100, output_tokens=10,
              cache_read_tokens=80, cache_miss_tokens=20, calls=1),
        Usage(input_tokens=150, output_tokens=20,
              cache_read_tokens=120, cache_miss_tokens=30, calls=1),
        Usage(input_tokens=200, output_tokens=30,
              cache_read_tokens=180, cache_miss_tokens=20, calls=1),
    ]
    turn = Usage()
    for u in calls:
        turn.add(u)
    assert turn.calls == 3, turn.calls
    tracker = CostTracker(pricing=ModelPricing.mimo())
    tracker.add(turn, elapsed=3.0, last_call=calls[-1])

    s = tracker.format_summary(context_window=10000)
    assert "[本轮消耗]" in s, s
    assert "费用/请求  $" in s and "单次均费" in s, s
    assert "3 次 API 请求（工具轮 2）" in s, s
    assert "输入 Token 未缓存 70 / 总输入 450 · 命中率 84.4%" in s, s
    assert "窗口占用   200 / 10K (2.0%)" in s, s
    assert "输入统计   API 总输入 450（未缓存 70 · 缓存重读 380）" in s, s
    assert "全局命中   84.4%" in s, s
    assert "本次缓存命中" not in s, s
    assert tracker.turn_calls == 3 and tracker.api_calls_total == 3
    full = tracker.format_full(context_window=10000)
    assert "用户轮次:        1  ·  API 请求: 3" in full, full
    assert "本轮费用:" in full and "全局命中率 84.4%" in full, full
    # 无缓存字段：与计价回退同语义（input 全算未缓存），不显示裸 0/0
    t2 = CostTracker(pricing=ModelPricing.unpriced())
    t2.add(Usage(input_tokens=100, output_tokens=5))
    s2 = t2.format_summary()
    assert "API 总输入 100（未缓存 100）" in s2, s2
    assert "命中率 N/A（无缓存数据）" in s2, s2
    print("✅ cost 展示 Block（分层口径 + API 请求计数 + 无缓存回退）")


def test_cost_stats_math_single_source():
    """核心口径回归（2026-10-21）：9.4% / 全局率计算 / 本轮费用 / 无缓存兜底。

    - 本轮命中率 = read / (miss + read)；不是最后一次请求的 read/input。
    - 全局命中率 = read / input_tokens（API 总输入）；不是 read/(read+miss)。
    - 字段矛盾时计算保留（CacheStats），显示按 OUT-584 为 N/A（⚠ usage-异常）。
    - 本轮费用 = total - 上一轮累计 = last_turn_cost。
    """
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import CostTracker, ModelPricing

    turn = Usage(input_tokens=174_300, output_tokens=2_500,
                 cache_read_tokens=16_400, cache_miss_tokens=157_900,
                 calls=15, elapsed=64.0)
    last = Usage(input_tokens=57_300, output_tokens=200,
                 cache_read_tokens=16_400, cache_miss_tokens=40_900,
                 calls=1)
    assert abs(turn.cache_stats().turn_hit_rate - 16_400 / 174_300) < 1e-12
    assert abs(last.cache_stats().global_hit_rate - 16_400 / 57_300) < 1e-12

    # 全局示例（显示值 1.0M/812.8K/217.0K；分母 API 总输入）
    g = Usage(input_tokens=1_000_000, output_tokens=3_700,
              cache_read_tokens=812_800, cache_miss_tokens=217_000,
              calls=27)
    assert abs(g.cache_stats().global_hit_rate - 0.8128) < 1e-12
    assert abs(g.cache_stats().turn_hit_rate - 812_800 / 1_029_800) < 1e-12

    tracker = CostTracker(pricing=ModelPricing.mimo())
    tracker.turn_usage = turn
    tracker.last_call_usage = last
    tracker.turn_costs = [{"cost": 0.2410, "tier": None}]
    tracker.total = g
    s = tracker.format_summary(context_window=1_000_000)
    assert "命中率 9.4%" in s, s
    # 该 total 字段矛盾（1.0M ≠ 812.8K + 217K）——按显示契约不给伪精确率。
    assert "全局命中   N/A（⚠ usage-异常）" in s, s
    assert "29%" not in s, f"29% 只能属于最后一次请求，不得出现在本轮: {s}"
    assert "费用/请求" in s and "单次均费" in s, s
    assert "平均费用" in s and "平均效率" not in s, s
    assert "窗口占用   57.3K / 1.0M (5.7%)" in s, s
    assert "本次缓存命中" not in s, s

    # 本轮费用 = 累计差值；单次均费 = 费用 / calls
    t2 = CostTracker(pricing=ModelPricing(
        input_price=0.27, output_price=1.1, cache_read_price=0.07))
    t2.add(Usage(input_tokens=1_000, output_tokens=100,
                 cache_read_tokens=800, cache_miss_tokens=200, calls=1))
    first = t2.last_turn_cost
    t2.add(Usage(input_tokens=2_000, output_tokens=200,
                 cache_read_tokens=1_600, cache_miss_tokens=400, calls=2))
    assert abs(t2.last_turn_cost - (t2.total_cost - first)) < 1e-12
    st = t2.stats(t2.turn_usage)[0]
    assert st is not None and st.avg_cost_per_call is not None
    assert abs(st.avg_cost_per_call - st.cost / 2) < 1e-12

    # 无缓存字段：input 全算未缓存；命中率 N/A，不出现“未缓存 0”
    t3 = CostTracker(pricing=ModelPricing.mimo())
    t3.add(Usage(input_tokens=100, output_tokens=5, calls=1))
    s3 = t3.format_summary()
    assert "未缓存 100 / 总输入 100" in s3, s3
    assert "命中率 N/A（无缓存数据）" in s3, s3
    assert "未缓存 0" not in s3, s3

    # 异常数据：比率计算仍按各自分母（CacheStats 单源），显示不给伪精确率。
    t4 = CostTracker(pricing=ModelPricing.mimo())
    t4.add(Usage(input_tokens=1_000, output_tokens=10,
                 cache_read_tokens=800, cache_miss_tokens=150, calls=1))
    assert abs(t4.turn_usage.cache_stats().turn_hit_rate - 800 / 950) < 1e-12
    assert abs(t4.total.cache_stats().global_hit_rate - 800 / 1_000) < 1e-12
    s4 = t4.format_summary()
    assert "命中率 N/A（⚠ usage-异常）" in s4, s4
    assert "全局命中   N/A（⚠ usage-异常）" in s4, s4
    assert "⚠ usage-异常" in s4, s4
    print("✅ 统计口径单源（9.4%/全局率计算/本轮费用/无缓存/异常显示）")


def test_step_cost_projection_and_session_report():
    """OUT-389：per-step CostEntry / turn 聚合 / 多定价快照 / Decimal/unit。"""
    from decimal import Decimal
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import (
        ModelPricing, PricingSnapshot, SessionCostReport, TurnCost)

    pricing_a = ModelPricing(input_price=1.0, output_price=2.0,
                             reasoning_price=2.0, symbol="$")
    pricing_b = ModelPricing(input_price=10.0, output_price=20.0,
                             reasoning_price=20.0, symbol="$")
    u1 = Usage(input_tokens=1_000_000, output_tokens=1_000_000)
    u2 = Usage(input_tokens=2_000_000, output_tokens=0)
    s1 = PricingSnapshot.capture(pricing_a, u1, at=1.0,
                                 provider="p1", model="m1", source="preset")
    s2 = PricingSnapshot.capture(pricing_b, u2, at=2.0,
                                 provider="p2", model="m2", source="preset")
    total = Usage()
    total.add(u1)
    total.add(u2)
    ev = {
        "event_id": "e1", "kind": "turn",
        "payload": {
            "turn": {"role": "assistant", "parts": [{"type": "text",
                                                     "text": "ok"}]},
            "usage": total.to_dict(),
            "step_usages": [u1.to_dict(), u2.to_dict()],
            "step_pricing": [s1.to_dict(), s2.to_dict()],
        },
    }
    tc = TurnCost.from_event(ev)
    assert len(tc.entries) == 2, tc
    assert tc.total_by_unit["USD"] == Decimal("23"), tc.total_by_unit
    assert tc.entries[0].pricing.model == "m1"
    assert tc.entries[1].pricing.model == "m2"
    assert tc.entries[0].total.to_dict()["amount"] == "3.0"

    report = SessionCostReport.from_events([ev])
    assert report.schema == 1
    assert len(report.turn_costs) == 1
    assert report.totals_by_unit["USD"].amount == Decimal("23")
    assert report.mixed_currency is False
    print("✅ OUT-389：per-step CostEntry/turn 聚合/多模型快照/Decimal")


def test_step_cost_unpriced_and_corrupt_are_explicit():
    """OUT-389：unpriced = None；损坏 pricing 不猜、不崩。"""
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import (
        ModelPricing, PricingSnapshot, SessionCostReport, TurnCost)

    u = Usage(input_tokens=10, output_tokens=2)
    s = PricingSnapshot.capture(ModelPricing.unpriced(), u, at=1.0,
                                provider="p", model="m")
    ev = {
        "event_id": "e-unpriced", "kind": "turn",
        "payload": {
            "turn": {"role": "assistant", "parts": []},
            "usage": u.to_dict(), "step_usages": [u.to_dict()],
            "step_pricing": [s.to_dict()],
        },
    }
    tc = TurnCost.from_event(ev)
    assert tc.total_by_unit == {}, tc
    assert tc.unpriced_entries == 1
    rep = SessionCostReport.from_events([ev])
    assert rep.totals_by_unit == {} and rep.unpriced_usage["entries"] == 1
    bad = dict(ev)
    bad["payload"] = {**ev["payload"], "step_pricing": [{"rates": "bad"}]}
    assert TurnCost.from_event(bad).entries == ()
    print("✅ OUT-389：unpriced amount=None；损坏 pricing 不损坏上下文")


def test_live_loop_step_pricing_done_cost_and_turn_result():
    """OUT-389：真实 loop/StreamSession done.cost + TurnResult cost 投影。"""
    from decimal import Decimal
    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent, Usage
    from deeparche.llm.pricing import ModelPricing, PricingSnapshot
    from deeparche.orch.service.stream import StreamSession

    class _LLM:
        active_provider = None

        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(type="text", delta="ok")
            yield StreamEvent(type="done", usage=Usage(
                input_tokens=1_000_000, output_tokens=1_000_000,
                calls=1))

    pricing = ModelPricing(input_price=1.0, output_price=2.0, symbol="$")
    ctx = ContextManager(system_message="s")
    loop = AgentLoop(llm=_LLM(), context=ctx, tools=ToolRegistry(),
                     max_turns=2)
    loop._step_pricing_provider = lambda usage: PricingSnapshot.capture(
        pricing, usage, at=1.0, provider="p", model="m",
        source="preset").to_dict()
    events = list(StreamSession(loop, "hello"))
    done = [e for e in events if e.type == "done"][-1]
    assert done.cost is not None and len(done.cost.entries) == 1, done.cost
    assert done.cost.total_by_unit["USD"] == Decimal("3.0"), done.cost
    assert done.usage is not None and done.usage.input_tokens == 1_000_000
    assert done.cost.total_by_unit["USD"] == Decimal("3.0")
    print("✅ OUT-389：loop step_pricing -> done.cost/TurnResult 投影")


def test_owner_aggregation_parent_child_model_calls():
    """OUT-393：父报告 Σ main+child；model_calls 独立 owner 不入主 total。"""
    from decimal import Decimal
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import (
        ModelPricing, PricingSnapshot, SessionCostReport,
        model_call_cost_entries)

    p = ModelPricing(input_price=1.0, output_price=2.0, symbol="$")
    u = Usage(input_tokens=1_000_000, output_tokens=0)
    s = PricingSnapshot.capture(p, u, at=1.0, provider="p", model="m")

    def _ev(eid: str) -> dict:
        return {
            "event_id": eid, "kind": "turn",
            "payload": {
                "turn": {"role": "assistant", "parts": []},
                "usage": u.to_dict(), "step_usages": [u.to_dict()],
                "step_pricing": [s.to_dict()],
            },
        }

    parent = SessionCostReport.from_events([_ev("main")], owner="main")
    child = SessionCostReport.from_events([_ev("child")],
                                          owner="subagent:sa-1")
    merged = SessionCostReport.from_events(
        [_ev("main")], owner="main", extra_entries=child.entries)
    assert merged.totals_by_unit["USD"].amount == Decimal("2")
    assert merged.by_owner["main"]["USD"] == Decimal("1")
    assert merged.by_owner["subagent:sa-1"]["USD"] == Decimal("1")

    model = model_call_cost_entries({"title": {
        "policy": "independent_line", "calls": 2,
        "input_tokens": 100, "output_tokens": 10,
        "cache_read_tokens": 0}})
    assert model and model[0].owner == "model_calls:title"
    assert model[0].total is None
    with_model = SessionCostReport.from_events(
        [_ev("main")], owner="main", extra_entries=list(model))
    assert "model_calls:title" in with_model.by_owner
    assert with_model.totals_by_unit["USD"].amount == Decimal("1")
    print("✅ OUT-393：parent=main+child；model_calls 独立 owner 不并入 total")


def test_keepalive_structured_cost_owner():
    """OUT-389：keepalive 也进入同一报告（owner=keepalive，不混用户轮）。"""
    from decimal import Decimal
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import (
        CostTracker, ModelPricing, PricingSnapshot, SessionCostReport)

    u = Usage(input_tokens=1_000_000, output_tokens=1_000_000)
    p = ModelPricing(input_price=1.0, output_price=2.0, symbol="$")
    snap = PricingSnapshot.capture(p, u, at=1.0, provider="p", model="m")
    tracker = CostTracker(pricing=p)
    tracker.add_keepalive(u, cost=3.0, pricing_snapshot=snap.to_dict())
    report = SessionCostReport.from_events(
        [], extra_entries=tracker.keepalive_entries)
    assert report.totals_by_unit["USD"].amount == Decimal("3")
    assert report.by_owner["keepalive"]["USD"] == Decimal("3")
    assert not report.turn_costs
    print("✅ OUT-389：keepalive owner/结构化金额进入 SessionCostReport")


def test_cost_data_event_projection_and_schema():
    """cost_data schema=2 可从事件重建；旧 schema 不加载。"""
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import CostTracker, ModelPricing, PricingSnapshot
    from deeparche.orch.session import rebuild_cost_data

    u = Usage(input_tokens=100, output_tokens=20)
    p = ModelPricing(input_price=1.0, output_price=2.0, symbol="$")
    s = PricingSnapshot.capture(p, u, at=1.0, provider="p", model="m")
    ev = {
        "event_id": "e-cost", "kind": "turn",
        "payload": {
            "turn": {"role": "assistant", "parts": []},
            "usage": u.to_dict(), "step_usages": [u.to_dict()],
            "step_pricing": [s.to_dict()],
        },
    }
    current = CostTracker(pricing=p).to_dict()
    rebuilt = rebuild_cost_data(current, [ev])
    assert rebuilt["schema"] == 2
    assert "turn_costs" not in rebuilt
    assert rebuilt["total"]["input_tokens"] == 100
    assert rebuilt["structured"]["entries"][0]["pricing"]["model"] == "m"
    assert rebuilt["structured"]["turn_costs"][0]["total_by_unit"]
    old = {"schema": 1, "total": {"input_tokens": 999}, "per_turn": []}
    assert CostTracker.from_dict(old).total.input_tokens == 0, \
        "schema=1 不得从 CostTracker.from_dict 加载"
    empty = rebuild_cost_data(old, [])
    assert empty["schema"] == 2
    assert empty["total"]["input_tokens"] == 0
    assert not empty.get("turn_costs")
    print("✅ OUT-389：cost_data 事件投影；旧 schema 不加载")


def test_cost_entry_matches_estimate_shared_parts():
    """B4：CostEntry tokens/rates 与 estimate 共用拆分，结果零漂移。"""
    from decimal import Decimal
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import (
        CostEntry, ModelPricing, PricingSnapshot)

    p = ModelPricing(input_price=3.0, output_price=15.0,
                     reasoning_price=9.0, cache_read_price=0.3,
                     cache_write_price=3.75, symbol="$")
    cases = [
        Usage(input_tokens=1_000, output_tokens=100),
        Usage(input_tokens=1_000, cache_read_tokens=800,
              output_tokens=100),
        Usage(input_tokens=1_000, cache_read_tokens=800,
              cache_write_tokens=100, output_tokens=100,
              reasoning_tokens=30),
    ]
    for usage in cases:
        snap = PricingSnapshot.capture(p, usage, at=1.0)
        entry = CostEntry.from_step(usage, snap, entry_id="e")
        assert entry.total is not None, usage
        assert entry.total.amount == Decimal(str(p.estimate(usage, 1.0))), \
            (usage, entry.total, p.estimate(usage, 1.0))
    print("✅ B4：CostEntry 与 estimate 共用 token 拆分")


def test_terminal_tool_call_turn_cost_and_diagnostics():
    """B5/B14：tool_call 终态回合进入报告；坏 pricing 只 partial。"""
    from decimal import Decimal
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import (
        ModelPricing, PricingSnapshot, SessionCostReport, TurnCost)
    from deeparche.orch.session import rebuild_cost_data

    p = ModelPricing(input_price=1.0, output_price=2.0, symbol="$")
    u1 = Usage(input_tokens=1_000_000, output_tokens=0)
    u2 = Usage(input_tokens=1_000_000, output_tokens=0)
    s1 = PricingSnapshot.capture(p, u1, at=1.0)
    s2 = PricingSnapshot.capture(p, u2, at=2.0)
    ev = {
        "event_id": "terminal-tool", "kind": "turn",
        "payload": {
            "turn": {"role": "assistant", "parts": [
                {"type": "tool_call", "id": "c1", "name": "x"}]},
            "usage": u2.to_dict(),
            "step_usages": [u1.to_dict(), u2.to_dict()],
            "step_pricing": [s1.to_dict(), s2.to_dict()],
        },
    }
    tc = TurnCost.from_event(ev)
    assert len(tc.entries) == 2 and tc.partial is False, tc
    report = SessionCostReport.from_events([ev])
    assert len(report.turn_costs) == 1
    assert report.totals_by_unit["USD"].amount == Decimal("2"), report
    rebuilt = rebuild_cost_data({}, [ev])
    assert rebuilt["schema"] == 2
    assert "turn_costs" not in rebuilt
    assert rebuilt["total"]["input_tokens"] == 2_000_000
    assert rebuilt["structured"]["partial"] is False

    bad = {**ev, "payload": {**ev["payload"],
                            "step_pricing": [{"rates": "bad"}]}}
    bad_tc = TurnCost.from_event(bad)
    assert bad_tc.entries == () and bad_tc.partial
    assert any(d["kind"] == "pricing_missing"
               for d in bad_tc.diagnostics)
    bad_report = SessionCostReport.from_events([bad])
    assert bad_report.partial and bad_report.diagnostics
    print("✅ B5/B14：tool_call 终态计成本；坏 pricing partial/diagnostics")

def test_cost_schema_and_money_type_gates():
    """M6：schema 只接受 int 2；Money 拒绝非有限金额/非字符串 unit。"""
    from decimal import Decimal

    good = {"schema": 2, "total": {"input_tokens": 1}, "per_turn": []}
    assert CostTracker.from_dict(good).total.input_tokens == 1
    for bad in (2.0, True, "2", 2.1, None):
        data = dict(good, schema=bad)
        assert CostTracker.from_dict(data).total.input_tokens == 0, bad
    missing = {"total": {"input_tokens": 1}}
    assert CostTracker.from_dict(missing).total.input_tokens == 0
    from deeparche.llm.pricing import is_current_cost_schema
    assert is_current_cost_schema(2)
    for bad_schema in (2.0, True, "2", 2.1, None):
        assert not is_current_cost_schema(bad_schema)
    import deeparche.orch.session as session_mod
    for bad_schema in (2.0, True, "2", 2.1, None):
        assert session_mod._current_cost_data(
            {"schema": bad_schema, "total": {"input_tokens": 3}}) == {}
    assert session_mod._current_cost_data(
        {"schema": 2, "total": {"input_tokens": 3}})["schema"] == 2

    assert Money.from_dict({"amount": "1.25", "unit": "USD"}) == Money(
        Decimal("1.25"), "USD")
    assert Money.from_dict({"amount": "1", "unit": ""}) == Money(
        Decimal("1"), "")
    empty = Money.from_dict({"amount": None})
    assert empty is not None and empty.amount is None and empty.unit == ""
    for raw in ("NaN", "Infinity", "-Infinity"):
        assert Money.from_dict({"amount": raw}) is None, raw
    for unit in (True, False, 1, None):
        assert Money.from_dict({"amount": "1", "unit": unit}) is None, unit
    print("✅ M6：schema/Money 类型闸门（正反例）")


def test_cache_rate_display_contract():
    """OUT-584：缓存命中率显示唯一契约（summary/full 同源）。

    - 真实缓存 + estimated 轮 -> ~X%（估算）
    - 只有 estimated、无缓存字段 -> N/A（无缓存数据）
    - 全真实 -> X%（无 ~ /（估算））
    - 有缓存但字段矛盾 -> N/A（⚠ usage-异常）
    - summary 与 full 对同一 total 同值
    """
    from deeparche.core.types import Usage
    from deeparche.llm.pricing import CostTracker, ModelPricing

    # A：此前真实缓存 + 异常估算轮（异常轮无缓存字段）——S1。
    t = CostTracker(pricing=ModelPricing.mimo())
    t.add(Usage(input_tokens=4_300_000, output_tokens=1_000,
                cache_read_tokens=3_900_000, cache_miss_tokens=400_000,
                calls=1), at=1.0)
    t.add(Usage(input_tokens=59_700, output_tokens=0, estimated=True,
                calls=1), at=2.0)
    expected = f"~{CostTracker._fmt_rate(3_900_000 / 4_359_700)}（估算）"
    s = t.format_summary()
    assert f"全局命中   {expected}" in s, s
    # 本轮（估算轮）没有缓存字段 -> 无缓存数据，不是“估算”。
    assert "命中率 N/A（无缓存数据）" in s, s
    assert "N/A（估算）" not in s, s
    full = t.format_full()
    assert f"全局命中率 {expected}" in full, full
    assert "（估算——" not in full, full
    assert "deepseek" not in full, full
    assert "API usage 异常" not in full, full
    assert "含估算值（仅展示）" in full, full

    # B：全程只有估算、无缓存字段 -> 无缓存数据（不能冒充“估算”）。
    t2 = CostTracker(pricing=ModelPricing.mimo())
    t2.add(Usage(input_tokens=12_000, estimated=True, calls=1))
    s2 = t2.format_summary()
    assert "命中率 N/A（无缓存数据）" in s2, s2
    assert "全局命中   N/A（无缓存数据）" in s2, s2
    assert "N/A（估算）" not in s2, s2
    assert "全局命中率 N/A（无缓存数据）" in t2.format_full()

    # C：全真实 -> 精确值，无估算标记。
    t3 = CostTracker(pricing=ModelPricing.mimo())
    t3.add(Usage(input_tokens=1_000, output_tokens=10,
                 cache_read_tokens=800, cache_miss_tokens=200, calls=1))
    s3 = t3.format_summary()
    assert "命中率 80.0%" in s3, s3
    assert "全局命中   80.0%" in s3, s3
    assert "~" not in s3 and "（估算）" not in s3, s3
    full3 = t3.format_full()
    assert "全局命中率 80.0%" in full3, full3
    assert "~" not in full3 and "（估算）" not in full3, full3

    # D：有缓存但字段矛盾（非估算）-> usage-异常。
    t4 = CostTracker(pricing=ModelPricing.mimo())
    t4.add(Usage(input_tokens=1_000, output_tokens=10,
                 cache_read_tokens=800, cache_miss_tokens=150, calls=1))
    s4 = t4.format_summary()
    assert "命中率 N/A（⚠ usage-异常）" in s4, s4
    assert "全局命中   N/A（⚠ usage-异常）" in s4, s4
    assert "全局命中率 N/A（⚠ usage-异常）" in t4.format_full()

    print("✅ 缓存命中率显示契约（估算/无缓存/真实/异常 + summary/full 同源）")

def test_loop_persists_turn_generation_elapsed():
    """TG1（PLAN-000423）：终态 assistant 事件持久化 turn 级生成耗时。

    - 多工具轮 = 全部 LLM 调用的生成阶段累计（不是最后一步、不是 step 相加）；
    - 中间 tool_call assistant 不写成本行（elapsed 保持 0）；
    - token/费用口径不变（只用已有 Usage.elapsed）。
    """
    import time as _time

    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import StreamEvent

    class TwoCallLLM:
        """两次调用：先工具轮，再终态——每步都有可测生成段。"""

        def __init__(self):
            self.calls = 0

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="text", delta="先查目录")
                _time.sleep(0.05)
                yield StreamEvent(type="tool_call", tool_call={
                    "name": "noop", "arguments": {}, "id": "c1"})
                yield StreamEvent(
                    type="done", content="",
                    usage=Usage(input_tokens=10, output_tokens=3, calls=1))
            else:
                yield StreamEvent(type="text", delta="最终答复")
                _time.sleep(0.05)
                yield StreamEvent(
                    type="done", content="最终答复",
                    usage=Usage(input_tokens=7, output_tokens=4, calls=1))

    tools = ToolRegistry()

    @tools.register(name="noop", description="noop",
                    parameters={"type": "object", "properties": {}})
    def noop(**kwargs):
        return "ok"

    ctx = ContextManager(system_message="s")
    sink_calls = []
    loop = AgentLoop(
        llm=TwoCallLLM(), context=ctx, tools=tools,
        usage_sink=lambda u, last, elapsed, steps: sink_calls.append(
            (u, last, elapsed, list(steps or ()))))
    events = list(loop.run_stream("任务"))
    assert events and events[-1].type == "done", events[-1:]
    assert any(e.type == "tool_call" for e in events)

    assistant_events = [
        e for e in ctx.events
        if e.kind == "turn"
        and (e.payload.get("turn") or {}).get("role") == "assistant"]
    assert len(assistant_events) == 2, assistant_events
    mid_usage = assistant_events[0].payload.get("usage") or {}
    assert mid_usage.get("elapsed") == 0.0, \
        f"中间 tool_call assistant 不写生成耗时: {mid_usage}"
    final_usage = assistant_events[-1].payload.get("usage") or {}
    assert final_usage.get("input_tokens") == 17, final_usage
    assert final_usage.get("output_tokens") == 7, final_usage
    assert final_usage.get("calls") == 2, final_usage
    assert final_usage.get("elapsed", 0.0) >= 0.08, \
        f"终态 elapsed 应为两调用累计（非末次）: {final_usage}"

    assert len(sink_calls) == 1, sink_calls
    sink_usage, _last, sink_elapsed, sink_steps = sink_calls[0]
    assert sink_elapsed == final_usage["elapsed"], (sink_elapsed, final_usage)
    assert sink_usage.input_tokens == 17 and sink_usage.output_tokens == 7
    assert [u.output_tokens for u in sink_steps] == [3, 4]
    print("✅ TG1：终态 assistant usage.elapsed = turn 累计生成耗时"
          "（中间工具轮不写；token 不变）")


def test_cancel_or_error_turn_never_fabricates_elapsed():
    """TG1：取消 partial 只写已知 turn elapsed；错误轮不伪造 assistant。"""
    import time as _time

    from deeparche.core.context import ContextManager
    from deeparche.core.loop import AgentLoop
    from deeparche.core.tools import ToolRegistry
    from deeparche.core.types import CANCELLED_MARKER, StreamEvent

    class CancelLLM:
        """第一调用完成工具轮；第二调用产出部分文本后取消（无 done 记账）。"""

        def __init__(self):
            self.calls = 0
            self.loop = None

        def stream(self, messages, tools=None, capabilities=None):
            self.calls += 1
            if self.calls == 1:
                yield StreamEvent(type="text", delta="先查")
                _time.sleep(0.05)
                yield StreamEvent(type="tool_call", tool_call={
                    "name": "noop", "arguments": {}, "id": "c1"})
                yield StreamEvent(
                    type="done", content="",
                    usage=Usage(input_tokens=10, output_tokens=2, calls=1))
            else:
                yield StreamEvent(type="text", delta="部分答复")
                self.loop.cancel()
                # 取消后 done 不被消费：该调用的 usage 不得进入已保存事实。
                yield StreamEvent(
                    type="done", content="部分答复",
                    usage=Usage(input_tokens=99, output_tokens=9, calls=1))

    tools = ToolRegistry()

    @tools.register(name="noop", description="noop",
                    parameters={"type": "object", "properties": {}})
    def noop(**kwargs):
        return "ok"

    ctx = ContextManager(system_message="s")
    llm = CancelLLM()
    loop = AgentLoop(llm=llm, context=ctx, tools=tools)
    llm.loop = loop
    events = list(loop.run_stream("任务"))
    assert events[-1].type == "done" and events[-1].content == CANCELLED_MARKER
    assistant_events = [
        e for e in ctx.events
        if e.kind == "turn"
        and (e.payload.get("turn") or {}).get("role") == "assistant"]
    assert len(assistant_events) == 2, assistant_events
    partial = assistant_events[-1].payload.get("usage") or {}
    assert partial.get("input_tokens") == 10, partial
    assert partial.get("output_tokens") == 2, partial
    assert partial.get("calls") == 1, partial
    assert partial.get("elapsed", 0.0) >= 0.04, \
        f"取消 partial 应写入已知 turn elapsed: {partial}"

    class ErrorLLM:
        def stream(self, messages, tools=None, capabilities=None):
            yield StreamEvent(
                type="error", delta="boom",
                usage=Usage(input_tokens=5, output_tokens=1, calls=1))

    err_ctx = ContextManager(system_message="s")
    err_loop = AgentLoop(llm=ErrorLLM(), context=err_ctx, tools=ToolRegistry())
    err_events = list(err_loop.run_stream("任务"))
    assert err_events[-1].type == "done"
    assert err_ctx.turns and all(t.role == "user" for t in err_ctx.turns), \
        "错误轮不得伪造 assistant 事件"
    assert not [e for e in err_ctx.events
                if e.kind == "turn"
                and (e.payload.get("turn") or {}).get("role") == "assistant"]
    print("✅ TG1：取消 partial 写已知 elapsed；错误轮不伪造")


if __name__ == "__main__":
    tests = [
        test_format_summary_in_no_double_count,
        test_format_summary_context_window,
        test_estimate_price_formula,
        test_usage_consistency,
        test_tok_s_display,
        test_claude_semantics,
        test_ctx_single_call_sample,
        test_turn_cumulative_display,
        test_multimodal_ctx_display,
        test_format_summary_last_call_mode,
        test_cost_display_block_contract,
        test_cost_stats_math_single_source,
        test_price_overrides_deepseek_schedule,
        test_cost_tiers_by_context_size,
        test_cost_tracker_per_step_pricing,
        test_cost_tier_display,
        test_cost_snapshot_reprice_immunity,
        test_cost_snapshot_persistence,
        test_cost_context_snapshot_resume,
        test_context_sample_without_last_call_never_uses_total,
        test_unpriced_tokens_only,
        test_restore_from_keeps_identity,
        test_step_cost_projection_and_session_report,
        test_step_cost_unpriced_and_corrupt_are_explicit,
        test_live_loop_step_pricing_done_cost_and_turn_result,
        test_owner_aggregation_parent_child_model_calls,
        test_keepalive_structured_cost_owner,
        test_cost_entry_matches_estimate_shared_parts,
        test_terminal_tool_call_turn_cost_and_diagnostics,
        test_cost_data_event_projection_and_schema,
        test_cost_schema_and_money_type_gates,
        test_cache_rate_display_contract,
        test_loop_persists_turn_generation_elapsed,
        test_cancel_or_error_turn_never_fabricates_elapsed,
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
        print(f"\n成本测试: {len(tests) - failed}/{len(tests)} 通过，{failed} 失败")
        sys.exit(1)
    print(f"\n成本测试全部通过 ✅（{len(tests)} 项）")
