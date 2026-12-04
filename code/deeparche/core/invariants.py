"""
运行时不变量 helper（2026-08-14——dsh 借鉴项 ③：不变量文化）。

实考 dsh（packages/runtime-diagnostics/invariants + 219 包 companion）后
提炼的三条纪律，本项目按"精兵简政"落地：

1. 只断言**模块拥有的跨事件/关系**（拒绝"方法存在"类伪断言——
   dsh 自己整改过一批并被判定无用）
2. 注册穷尽性：每个关键模块在 tests/test_invariants.py 编号清单里
   表态——有契约或明确理由
3. 空实现给理由：清单中"无运行时不变量"的模块必须写明原因

双态策略（与 dsh 的差异——刻意为之）：
- dsh 生产默认抛 InvariantError（fail-fast 服务）
- 本项目是生成器架构——中途 throw 改变 loop 行为（违反 0 回归底线），
  因此：**默认 warn（生产行为不变）；DACH_STRICT_INVARIANTS=1 时
  抛错（开发期 fail-fast）**

用法：
    from deeparche.core.invariants import invariant
    invariant(cond, "tool_call↔tool_result 配对破裂", package="loop")
"""

from __future__ import annotations

import os
import warnings

# 严格模式环境开关（dev 期 fail-fast——CI/开发机可设；生产默认不设）
STRICT_ENV = "DACH_STRICT_INVARIANTS"


class InvariantError(RuntimeError):
    """运行时不变量破坏（严格模式抛出——稳定错误标识）。"""

    def __init__(self, package: str, message: str) -> None:
        self.package = package
        super().__init__(f'invariant violated by "{package}": {message}')


def invariant(condition: bool, message: str, *, package: str = "core") -> None:
    """运行时不变量断言（默认 warn / 严格模式 fail-fast）。

    Args:
        condition: 不变量条件（False = 破坏）
        message: 不变量陈述（人类可读——断言的是**关系**而非实现细节）
        package: 拥有该不变量的模块名（dsh 同款溯源）
    """
    if condition:
        return
    if os.environ.get(STRICT_ENV):
        raise InvariantError(package, message)
    warnings.warn(
        f"[不变量] {package}: {message}（DACH_STRICT_INVARIANTS=1 时改为抛错）",
        RuntimeWarning,
        stacklevel=2,
    )
