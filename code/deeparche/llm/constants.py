"""
LLM 连接层默认值单源（2026-09-13——工具默认与信息可见性批次·子项 22）。

此前 timeout=120.0 / max_retries=3 在 adapter / client / providers /
subagent_models 四处重复声明（漂移风险）；本模块唯一声明，各消费方引用。

职责：llm 层（仅标准库）；不承载协议逻辑。
"""

from __future__ import annotations

DEFAULT_TIMEOUT_S = 300.0  # 请求读超时（秒——三家协议统一）
# 2026-10-19（用户裁定）：120 → 300——流式读超时须覆盖**最长思考段**；
# 120s 会在长思考/长工具轮上被误杀。本值是连接层单源：`[providers.*].timeout`
# 缺省、通道 C（含摘要）缺省、子代理模型调用缺省全部继承它。
DEFAULT_MAX_RETRIES = 3    # SDK 重试次数
