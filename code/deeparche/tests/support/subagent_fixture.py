"""测试用子代理装配夹具（P3 2026-10-22）。

`SubAgentDeps.assembler` 是必填的 orch 协议（唯一实现
`ProductSessionAssembler`）；测试构造 manager 时经 `with_assembler(...)`
统一注入，禁止再写手工装配回退。
"""

from __future__ import annotations

from typing import Any

from deeparche.orch.subagent import SubAgentDeps
from deeparche.product.orch.assembly import ProductSessionAssembler


def with_assembler(**kw: Any) -> SubAgentDeps:
    """构造 SubAgentDeps：默认注入产品装配器（可显式覆盖）。"""
    kw.setdefault("assembler", ProductSessionAssembler())
    return SubAgentDeps(**kw)


def make_agent_instance_loader(cfg: Any, model_calls: Any = None):
    """测试夹具：产品子实例装载器（生产私有符号只在此封装）。"""
    from deeparche.product.orch.assembly import _make_agent_instance_loader
    return _make_agent_instance_loader(cfg, model_calls)


def child_approval_builder(*, provider_getter, model_getter, tool_getter):
    """测试夹具：产品子代理 approval builder（私有符号只在此封装）。

    为什么需要：`model_calls_service` 晚绑定盒是**装配实现细节**——
    reviewer 接 child `[model_calls]` 的端到端测试必须用与生产同一条
    builder（避免测试自写第二份而漏测真实接线）。生产私有符号不出现在
    `tests/test_*.py`（O5 契约）；本文件位于 `tests/support/`（夹具区）。
    """
    from deeparche.product.orch.assembly import _make_child_approval_builder
    return _make_child_approval_builder(
        provider_getter=provider_getter, model_getter=model_getter,
        tool_getter=tool_getter)
