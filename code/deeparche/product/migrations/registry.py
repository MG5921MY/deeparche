"""迁移清单与元数据（静态声明；不执行任何迁移）。

边界（PROP-000115 / PLAN-000468）：

- 只登记迁移的 id / 源与目标格式 / 范围 / 稳定入口 / 报告格式 /
  幂等与备份边界；不 import 具体迁移实现；
- 不探测数据、不创建文件、不在导入时触发迁移；
- 运行时永远不自动迁移：新存储遇到旧格式 fail-visible，由用户显式运行
  ``deeparche-migrate-sessions``；
- 未来迁移追加到 ``MIGRATIONS``（同一 ``MigrationSpec`` 形状），不在此层
  实现迁移逻辑。
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class MigrationSpec:
    """单个迁移的静态元数据（无行为、无 I/O、无副作用）。"""

    id: str
    from_format: str
    to_format: str
    scope: str
    module: str
    entrypoint: str
    report_format: str
    idempotent: bool
    dry_run: bool
    backup: str
    staging: str
    startup: str
    console_script: str


MIGRATIONS: tuple[MigrationSpec, ...] = (
    MigrationSpec(
        id="session-storage-0.50.10",
        from_format="0.50.10 File session backend",
        to_format="per-session SQLite",
        scope="sessions",
        module="deeparche.product.migrations.session_storage",
        entrypoint="deeparche.product.migrations.session_storage:main",
        report_format="session-storage-migration/v2",
        idempotent=True,
        dry_run=True,
        backup=".migration-backup/<run>/<sid>/",
        staging="hidden .migration-staging/.migration-import-* + atomic replace",
        startup="never automatic; runtime fail-visible (migration required)",
        console_script="deeparche-migrate-sessions",
    ),
)


def get_migration(migration_id: str) -> MigrationSpec:
    """按 id 返回迁移元数据；未知 id 显式 ``KeyError``（不做模糊匹配）。"""
    for spec in MIGRATIONS:
        if spec.id == migration_id:
            return spec
    raise KeyError(f"未知迁移 id：{migration_id}")
