"""
deeparche.product.orch.model_calls —— 通道 C：SystemModelCall（批 S1 2026-09-23）。

**产品替系统问模型**的唯一通道（审批决策 / 命名 / 摘要…）：

    SystemModelCallService.invoke("<spec>", **fields) -> 解析后的 JSON 值或文本
        └── ModelCallSpec（契约：kind/prompt/输入映射/output_mode/失败策略/审计/成本）

- 单次、无状态、输出按 Spec 契约（`json` 默认 / `text`）、失败按 Spec fallback
  （decision→ask 保守）；
- **不是工具**：不进 ToolRegistry / list_schemas（模型不可见——守卫有测试）；
- 配置唯一真源 `[model_calls.<name>]`（deeparche.toml；旧别名
  `[approval.reviewer]` 已删除——出现即 SpecError）；
- 成本独立行（`cost_policy=independent_line`——不并入主会话）。

新增能力 = **加 Spec**（禁止新开 Service/工具通道）。
S2（title——`product/orch/auto_title.py`）/ S3（summarize——
`product/orch/model_calls/summarizer.py`）已接线。

**判别型审阅后端**（2026-10-14）：`DiscriminatorReviewer`——TypeSafe Jev / Laya
的 `/v1/systemone` 契约，走官方 `typesafe-sdk`（**不经通道 C 的 LLM 路径**，
因为判别型非对话：无流式、无生成、单次无状态）。由
`[model_calls.reviewer].backend="discriminator"` 启用；与对话型 reviewer
**同一 `decide()` 契约**（`allow`/`deny`/`ask`）⇒ 调用方零感知。
本模块**顶层不导入 `typesafe_sdk`**（延迟到构造期）——未安装 SDK 不影响
包导入与其他 Spec 使用。

公共面：
    SystemModelCallService / InvokeResult / ModelCallSpec / SpecError /
    default_specs / parse_json_output / fallback_value /
    SystemModelSummarizer / render_fold_turns / DiscriminatorReviewer
"""

from deeparche.product.orch.model_calls.discriminator import (
    DiscriminatorReviewer,
)
from deeparche.product.orch.model_calls.parsers import (
    fallback_value,
    parse_json_output,
)
from deeparche.product.orch.model_calls.service import (
    InvokeResult,
    SystemModelCallService,
)
from deeparche.product.orch.model_calls.spec import (
    FALLBACK_BY_KIND,
    KINDS,
    ModelCallSpec,
    SpecError,
    default_specs,
)
from deeparche.product.orch.model_calls.summarizer import (
    SystemModelSummarizer,
    render_fold_turns,
)

__all__ = [
    "DiscriminatorReviewer",
    "FALLBACK_BY_KIND",
    "KINDS",
    "InvokeResult",
    "ModelCallSpec",
    "SpecError",
    "SystemModelCallService",
    "SystemModelSummarizer",
    "default_specs",
    "fallback_value",
    "parse_json_output",
    "render_fold_turns",
]
