"""低层运行时宿主：`HarnessHost`（进程级 session 生命周期协调器）。

- `harness_host.py`：`HarnessHost`（registry / writer lease / generation，
  单源复用 `product.api.owner.RuntimeOwner`）。

边界（DEC-000126 D6）：本包只保留低层运行时宿主，只被
`product.harness` 使用；渠道启动、选项、生命周期与中断收口属于
`product.process`。本包不 import `product.cli` / `product.process`；
`product.api` / `product.channels` 不 import 本包。
"""

from .harness_host import (
    HarnessHost,
    OpenResult,
    WriterHeld,
    WriterLease,
    WriterLeaseError,
    WriterLeaseMismatch,
)

__all__ = [
    "HarnessHost",
    "OpenResult",
    "WriterHeld",
    "WriterLease",
    "WriterLeaseError",
    "WriterLeaseMismatch",
]
