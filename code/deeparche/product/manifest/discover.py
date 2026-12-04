"""
清单包发现（批 C2 2026-09-22）。

按**有序扫描根**发现 `<kind>.toml` 清单包——优先级/覆盖/去重/容错统一
（与 loader 同属清单包子系统；`product/manifest/` 单源）。

规则（与架构文档一致）：
- 扫描对象 = `<根>/<包目录>/<kind>.toml`（**一层**、`sorted`——顺序确定）；
- **不扫裸代码目录**：目录里没有 `<kind>.toml` 就不是清单包（`.py` 永不
  自动加载——见 `.tasks/REJECT/tools目录扫描注册通道.md`）；
- 扫描根**有序**（高优先级在前）：项目锚定 → 显式声明 → 用户级 → 产品内置；
- 同 `name`：高优先级胜出（首个胜出——低者被覆盖，`warn_shadowed` 可告警）；
- 同目录（清单真实路径相同）出现于多个根 → 去重（先见者优先）；
- `enabled=false` → 跳过；tool 包静默，agent/channel 保留 stderr 可见提示；
- 解析失败：`on_error="warn"` 可见跳过（发现容错）/ `"raise"` 上抛
  （产品资产 fail-visible）。

边界：本模块只**发现**（找 + 校验 + 排优先级）——不注册、不 import 实现、
不执行业务；注册归各 registry 适配器（agent/tool/channel）。
"""

from __future__ import annotations

import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from deeparche.product.manifest.loader import (
    ManifestError,
    ManifestPack,
    load_manifest,
)

# 扫描根来源（语义标签——告警/文档用；顺序即优先级，高在前）
ORIGINS = ("project", "declared", "user", "builtin")

_ON_ERRORS = ("warn", "raise")


@dataclass(frozen=True)
class ScanRoot:
    """一个扫描根（目录——其下**一层**子目录即候选清单包）。

    字段：
        path: 根目录（不存在 = 跳过——不报错，配置了未创建是常态）
        origin: 来源标签（project/declared/user/builtin——告警可读性）
    """

    path: Path
    origin: str = "declared"

    def __post_init__(self) -> None:
        if self.origin not in ORIGINS:
            raise ValueError(
                f"未知扫描根来源 {self.origin!r}（可用: {'/'.join(ORIGINS)}）")


def discover_manifests(
    kind: str,
    roots: Sequence[ScanRoot],
    *,
    name_must_equal_dir: bool = False,
    on_error: str = "warn",
    warn_shadowed: bool = False,
) -> list[ManifestPack]:
    """发现清单包（高优先级在前——同 name 首个胜出）。

    Args:
        kind: 清单类型（tool/agent/channel——决定扫哪个文件名）
        roots: 有序扫描根（高优先级在前）
        name_must_equal_dir: name 策略（透传 load_manifest——产品包 True）
        on_error: 解析失败策略（"warn" 可见跳过 | "raise" 上抛）
        warn_shadowed: 低优先级同名被覆盖时 stderr 告警（默认静默——
            覆盖是设计内语义；调试配置分层时可开）

    Returns:
        清单包列表（高优先级在前；同名只保留最高优先级者；已跳过
        `enabled=false`）

    Raises:
        ValueError: on_error 取值非法
        ManifestError: on_error="raise" 且某清单校验失败
    """
    if on_error not in _ON_ERRORS:
        raise ValueError(
            f"on_error 应为 {'/'.join(_ON_ERRORS)}——实际: {on_error!r}")
    found: list[ManifestPack] = []
    winner: dict[str, ManifestPack] = {}
    seen_paths: set[Path] = set()

    for root in roots:
        base = Path(root.path)
        if not base.is_dir():
            continue
        for child in sorted(base.iterdir()):
            if not child.is_dir():
                continue
            manifest = child / f"{kind}.toml"
            if not manifest.is_file():
                continue  # 无清单入口 = 非清单包（裸代码/资源目录不扫）
            real = manifest.resolve()
            if real in seen_paths:
                continue  # 同目录多根命中——去重（先见者优先）
            seen_paths.add(real)
            try:
                pack = load_manifest(manifest,
                                     name_must_equal_dir=name_must_equal_dir)
            except ManifestError as exc:
                if on_error == "raise":
                    raise
                print(f"warning: 清单包跳过（{root.origin}）{manifest}: "
                      f"{exc.detail or exc}", file=sys.stderr)
                continue
            if not pack.enabled:
                # tool 包 enabled=false 是显式关闭：安静 skip；agent/channel
                # 保留原有可见提示（其消费方/测试依赖）。
                if kind != "tool":
                    print(f"note: 清单包已禁用（enabled=false——{root.origin}）: "
                          f"{pack.name}（{manifest}）", file=sys.stderr)
                continue
            prior = winner.get(pack.name)
            if prior is not None:
                if warn_shadowed:
                    print(f"warning: 清单包同名覆盖: {pack.name!r}——"
                          f"{root.origin}（{manifest.parent}）被更高优先级 "
                          f"{prior.path.parent} 覆盖（保留高优先级）",
                          file=sys.stderr)
                continue  # 高优先级已胜出（首个胜出——对齐 agents 现语义）
            winner[pack.name] = pack
            found.append(pack)
    return found
