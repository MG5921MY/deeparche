"""
model_info 工具注册——模型目录查询（builtin 薄封装——2026-08-19 P3'）。

职责：工具 schema + 委托 orch/providers.build_model_catalog 的装配期产物
（闭包捕获静态文本——查询=常量返回——运行期零解析——缓存安全）。

统一开关语义（用户定稿——2026-08-19 03:32/03:55）：
- **始终注册**（无特例——与 subagent 工具 model/thinking_effort 参数同构）
- 关闭时（allow_model_change=False）查询 → **返回可感知提示**："已拒绝：
  模型更换未开启——需要配置 [subagent] allow_model_change=true"——报告
  关闭字段——**模型不得自行修改配置——向用户转述并申请开启——决策权
  在用户**（申请模式）
- 开启时 → 返回目录文本（JSONL——每模型一个 JSON 对象）

分层：orch 数据计算（build_model_catalog）/ builtin 展示（本文件）——
本层不 import orch 类型（duck-typing——与 subagent_tool 同款约束）。
"""

from __future__ import annotations

from typing import Any, Callable

from deeparche.core.tools import ToolRegistry


def register_model_info_tool(registry: ToolRegistry,
                             catalog_provider: Callable[..., str],
                             allow_model_change: bool, *,
                             page_size: int = 200) -> None:
    """注册 model_info 工具（模型可见——目录查询）。

    Args:
        registry: 目标工具注册表（工具名 "model_info"）
        catalog_provider: 目录生成回调（**每次查询时调用**——build_model_catalog
            产物；时变定价下 `now` 为查询时刻生效价——`at` 标注；开关关闭
            时不调用）
        allow_model_change: [subagent] allow_model_change 开关（装配期锁定
            ——描述文案常量——会话内稳定）

    工具参数：
        provider: 可选过滤（供应商 id——缺省 = 全部）
    """
    if registry.has("model_info"):
        return  # 幂等（嵌套 manager 同回调注册——防重复）
    if allow_model_change:
        desc = (
            "查询可用模型目录（JSONL——每行一个模型 JSON 对象：供应商/模型/"
            "思考档位/成本（每百万 token——未配置为 null；含时段规则 "
            "overrides 与查询时刻生效价 now——实际计费按调用完成时刻快照）/"
            "完整能力（多模态/上下文/输出上限等）——subagent 工具 "
            "model/thinking_effort 参数的选择依据——支持 provider 参数按"
            "供应商过滤）"
        )
    else:
        desc = (
            "查询可用模型目录（当前被拒绝——需要配置 [subagent] "
            "allow_model_change=true 开启——请向用户申请）"
        )

    def _info(**kw: Any) -> str:
        # 关闭时：可感知提示（已拒绝 + 报告关闭字段 + 申请模式——模型不得
        # 自行修改配置——决策权力在用户——2026-08-19 03:55 用户明确）
        if not allow_model_change:
            return (
                "已拒绝：模型更换未开启——需要配置 [subagent] "
                "allow_model_change=true（供应商/模型/思考强度选择权限由"
                "用户决定——请向用户申请开启后重试）\n"
                "（可调用 config_info 查询该节/键的写法与可粘贴片段"
                "——只读，不会改动配置）"
            )
        # 2026-11-13（OUT-000233）：provider 过滤 + 分页在数据层一次完成；
        # 默认页大小经 ToolLimits（[tools.model_info].page_size）注入。
        provider = str(kw.get("provider", "") or "").strip()
        # 2026-11-13（OUT-000234 B3）：schema 的 0=不限必须落实——
        # 只有**未传** top 才用 page_size；显式 0 保留为不限（不分页）。
        raw_top = kw.get("top")
        try:
            top = (int(page_size or 0) if raw_top is None
                   else max(0, int(raw_top)))
        except (TypeError, ValueError):
            top = int(page_size or 0)
        try:
            offset = max(0, int(kw.get("offset") or 0))
        except (TypeError, ValueError):
            offset = 0
        catalog_text = catalog_provider(
            provider=provider, top=top, offset=offset)
        if provider and not catalog_text:
            return (f"未找到供应商 {provider} 的模型（可用目录见全量查询——"
                    f"不传 provider 参数）")
        return catalog_text

    registry.add(
        name="model_info",
        description=desc,
        parameters={
            "type": "object",
            "properties": {
                "provider": {
                    "type": "string",
                    "description": "供应商过滤（可选——缺省 = 全部供应商；"
                                   "目录大时按需过滤）",
                },
                "top": {
                    "type": "integer",
                    "description": "本页模型数（缺省 = [tools.model_info].page_size；"
                                   "0=不限）",
                },
                "offset": {
                    "type": "integer",
                    "description": "本页起始序号（0-based；默认 0；分页时末尾"
                                   "追加 _page JSON 行给出 total/remaining）",
                },
            },
            "required": [],
        },
        fn=_info,
        read_only=True,
        risk_level="low",
        path_args=(),
    )
