# 产品迁移管理面（`deeparche.product.migrations`）

显式版本迁移的唯一产品入口。迁移**永不自动执行**：新运行时遇到旧格式
fail-visible，提示用户运行 `deeparche-migrate-sessions`；本包不在启动路径
探测/迁移，也不双写。

## 稳定公共面

| 面 | 值 |
|---|---|
| 控制台入口 | `deeparche-migrate-sessions`（随产品 wheel 分发） |
| 模块入口 | `python -m deeparche.product.migrations.session_storage` |
| 迁移清单 | `deeparche.product.migrations.registry`（静态元数据，不执行） |

旧模块路径 `deeparche.product.orch.session_migration` 已删除，不保留 alias。

## 当前迁移

| id | 源格式 | 目标 | 范围 | 报告格式 |
|---|---|---|---|---|
| `session-storage-0.50.10` | 0.50.10 File 会话后端 | per-session SQLite | sessions | `session-storage-migration/v2` |

## 命令

```bash
# 产品入口：工作区根目录（自动解析 .deeparche/sessions 与 .deeparche/uploads）
deeparche-migrate-sessions --workspace <workspace> --dry-run --json
deeparche-migrate-sessions --workspace <workspace> --report migration.json

# 高级入口：直接指定 sessions 目录（uploads 不猜测，需显式 --uploads-dir）
python -m deeparche.product.migrations.session_storage \
    --sessions-dir <workspace>/.deeparche/sessions --dry-run --json
```

## 版本 / 备份 / 幂等

- **版本**：报告格式 `session-storage-migration/v2`；读取的旧格式为
  `0.50.10` File 物理布局；不改会话存储 schema。
- **备份**：默认 `--keep-old` 把旧文件/旧 `.state`/旧 uploads 移到
  `<sessions>/.migration-backup/<run>/<sid>/`；`--delete-old` 仅在原地模式
  显式删除（不可回滚）。
- **幂等**：目标已有 `session.db` ⇒ `already_migrated` 跳过；残留旧文件仍按
  keep-old/delete-old 收尾；中断残留的 meta cache 会幂等修复。
- **原子性**：逐会话 hidden staging + 校验 + 原子替换；失败不替换目标。
- **隔离输出**：`--output-dir` 可输出到 sibling 目录，源目录保持只读；
  输出模式不移动源文件。

## 新增迁移

在 `registry.py` 的 `MIGRATIONS` 追加 `MigrationSpec`（静态元数据），
实现放独立模块并保持 `python -m ...` 与 console entry 稳定；本层不写迁移
逻辑、不自动执行。
