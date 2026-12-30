"""Harness 启动前只读投影（BootstrapInfo——不建 runtime/journal）。

DEC-000126 D1/D5 边界：启动前配置/来源/模型/信任的只读事实属于 harness
公共面（`process` 负责 auth/env 写入；CLI 只消费投影）。本模块不实例化
`ProductRuntime`、不创建会话/事件日志/队列，不写任何文件；全部数据复用
既有配置单源：

- 配置：`product.orch.config.load_config`（来源层读取）；
- 来源：`resolve_config_source`（首个有配置的层即来源）；
- 供应商/模型：`orch.providers.load_providers` + `select_model`；
- 模型级 thinking：`orch.model_config.resolve_model_config`；
- 信任/路径：`WorkspaceService.trust_status` + `workspaces.config_paths`。

    from deeparche.product.harness import bootstrap

    info = bootstrap("/path/to/workspace")
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field

from deeparche.product.harness.contracts import (
    ConfigPathInfo,
    ConfigSourceInfo,
    WorkspaceTrustInfo,
)

__all__ = ["BootstrapInfo", "bootstrap"]


@dataclass(frozen=True)
class BootstrapInfo:
    """启动前只读事实（provider/model/protocol/thinking/trust/config_paths）。

    `config` 是唯一生效配置真源的配置字典（DEFAULTS 基线 + 该单源文件；
    只读副本，不是第二配置源）；`source` 是生效配置层（local/user/none）；
    `trust` 是精确 work_dir 的信任状态；`config_paths` 与启动台 `trust_paths`
    同源（仅诊断候选，实际只加载生效真源）。
    """

    work_dir: str
    config: dict = field(default_factory=dict)
    source: ConfigSourceInfo = ConfigSourceInfo(layer="none")
    provider: str = ""
    model: str = ""
    protocol: str = ""
    thinking: bool = False
    trust: WorkspaceTrustInfo | None = None
    config_paths: tuple[ConfigPathInfo, ...] = ()


def _config_path_rows(work_dir: str) -> tuple[ConfigPathInfo, ...]:
    """信任/授权位置投影（与 `HarnessService.startup` 同一映射）。"""
    from deeparche.product.orch.workspaces import config_paths

    return tuple(
        ConfigPathInfo(
            tier=str(cp.tier),
            label=str(cp.label),
            name=str(cp.name),
            path=(str(cp.path) if cp.path is not None else None),
            exists=bool(cp.exists),
            root=str(cp.root),
        )
        for cp in config_paths(work_dir)
    )


def bootstrap(work_dir: str | None = None, *, provider: str | None = None,
              model: str | None = None) -> BootstrapInfo:
    """读取启动前只读事实（不建 runtime/journal，不写盘）。

    Args:
        work_dir: 工作区基准（缺省 = 当前目录；归一为绝对路径）。
        provider: 显式供应商 id（None = `[agent].provider` 或首个供应商）。
        model: 显式模型（None = 供应商 default_model）。

    Raises:
        ValueError: 配置/供应商/模型解析错误（fail-visible，不静默降级）。
    """
    from deeparche.orch.model_config import resolve_model_config
    from deeparche.orch.providers import load_providers, select_model
    from deeparche.product.orch.config import (
        load_config,
        resolve_config_source,
        resolve_session_config,
    )
    from deeparche.product.orch.workspace_service import WorkspaceService
    from deeparche.product.orch.workspaces import normalize_path

    root = normalize_path(os.path.abspath(str(work_dir or os.getcwd())))
    config = load_config(root)
    source = resolve_config_source(root)

    providers = load_providers(config)
    default_provider = resolve_session_config(config).agent_provider
    active_id = str(provider or default_provider or "")
    if not active_id and providers:
        active_id = next(iter(providers))
    spec = providers.get(active_id) if active_id else None
    if active_id and spec is None:
        raise ValueError(
            f"未找到供应商: {active_id}（可用: {', '.join(providers)}）")

    requested_model = str(model or "")
    if spec is not None:
        start_model = select_model(spec, requested_model or None)
    else:
        start_model = requested_model

    model_cfg = resolve_model_config(
        start_model, config, {},
        model_map=(getattr(spec, "model_map", None) if spec is not None else None))
    status = WorkspaceService(root).trust_status(root)

    return BootstrapInfo(
        work_dir=root,
        config=dict(config),
        source=ConfigSourceInfo(
            layer=str(source.layer),
            dir=(str(source.dir) if source.dir is not None else None),
            label=str(source.label),
        ),
        provider=str(getattr(spec, "id", "") or active_id),
        model=start_model,
        protocol=str(getattr(spec, "protocol", "") or ""),
        thinking=bool(model_cfg.get("thinking")),
        trust=WorkspaceTrustInfo(
            path=str(status.path), trusted=bool(status.trusted),
            exact=bool(status.exact), active=bool(status.active)),
        config_paths=_config_path_rows(root),
    )
