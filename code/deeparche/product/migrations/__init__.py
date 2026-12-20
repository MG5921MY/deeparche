"""产品层迁移管理面（显式迁移；稳定公共入口）。

边界（PROP-000115 / PLAN-000468）：

- 本包只暴露**静态迁移清单/元数据**；不自动探测、不自动执行、不双写；
- 具体迁移实现按需导入（如 ``session_storage.main``），本包导入时不加载；
- 稳定公共面：``deeparche-migrate-sessions`` 控制台入口与
  ``python -m deeparche.product.migrations.session_storage``；
- 运行时遇到旧格式由存储后端 fail-visible 提示迁移，不在启动路径迁移。
"""

from deeparche.product.migrations.registry import (
    MIGRATIONS,
    MigrationSpec,
    get_migration,
)

__all__ = ["MIGRATIONS", "MigrationSpec", "get_migration"]
