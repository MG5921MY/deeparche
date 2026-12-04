"""
deeparche.product.manifest —— 统一清单包（Manifest Pack）子系统。

清单包 = 一个目录 + 一个 `<kind>.toml` 清单入口 + 实现/资源：

    <包目录>/tool.toml       # kind=tool（entry.py:register + 资源）
    <包目录>/agent.toml      # kind=agent（预设字段 + system.md）
    <包目录>/channel.toml    # kind=channel（渠道声明——批 C3 起）

职责（架构：`.tasks/PLAN/统一清单包扫描架构-20260922.md`）：
- `loader`：解析/字段校验/对象化（**单源**——所有 kind 同一契约，
  fail-visible）；
- `discover`（批 C2）：按有序扫描根发现清单包（优先级/覆盖/去重/enabled）。

边界：本包只做「发现 + 加载 + 校验」——不 import 实现、不执行业务、不
发明队列语义；渠道/工具/智能体的注册由各自 registry 适配。

公共面：
    ManifestPack / ManifestError / load_manifest / kind_of / KINDS /
    ScanRoot / ORIGINS / discover_manifests
"""

from deeparche.product.manifest.discover import (
    ORIGINS,
    ScanRoot,
    discover_manifests,
)
from deeparche.product.manifest.loader import (
    KINDS,
    ManifestError,
    ManifestPack,
    kind_of,
    load_manifest,
)

__all__ = [
    "KINDS",
    "ORIGINS",
    "ManifestError",
    "ManifestPack",
    "ScanRoot",
    "discover_manifests",
    "kind_of",
    "load_manifest",
]
