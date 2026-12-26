"""
统一清单包加载器（Manifest Pack——批 C1 2026-09-22）。

定位（架构：`.tasks/PLAN/统一清单包扫描架构-20260922.md`）：
**所有声明式资产清单（tool.toml / agent.toml / channel.toml…）的唯一解析
与字段校验入口**——路径单一。此前 tool（产品包/用户工具）与 agent 各有一套
解析（`product/tools/registry.py` 内联 + `product/orch/tools_loader.py::
_parse_manifest` + `product/orch/agents.py::load_preset`）——已出现语义漂移：
`enabled` 非布尔值静默放行、`name` 空串静默回退、解析错误一处告警一处上抛。
本模块收口为一份契约。

清单包（Manifest Pack）：

    <包目录>/<kind>.toml     # 唯一清单入口（文件名 = kind——agent/tool/channel）
    实现 / 资源              # kind 专属（tool：entry.py；agent：system.md…）

字段契约（[kind] 节内）：

| 字段 | 必填 | 语义 |
|------|------|------|
| `name` | 否 | 资产 id；缺省 = 目录名；**声明了但非法**（非字符串/空白）→ 失败（不静默回退） |
| `description` | 否 | 稳定描述（缓存红线：无版本号/无动态数量）；缺省 "" |
| `entry` | kind=tool | `"路径.py:函数名"`（相对清单目录；绝对/`~` 可用）；文件存在性由**加载步骤**校验（enabled=false 的包可跳过——不被坏 entry 阻塞） |
| `enabled` | 否 | 缺省 true；`false` = 跳过（由调用方执行）；非布尔 → 失败 |
| kind 专属节 | 否 | `[tool]`/`[agent]`/`[channel]` 内扩展字段——本加载器**不解释**，原样交调用方 |

校验失败一律 `ManifestError`（`ValueError` 子类——fail-visible：显式声明的
代码资产静默失效最坏，见 `.tasks/REJECT/tools目录扫描注册通道.md`）。

边界：
- 只做「解析 + 校验 + 对象化」——**不** import 实现、**不**执行业务、**不**
  扫目录（发现归 `product/manifest/discover.py`）；
- `name` 与目录名是否必须一致（产品包策略）由调用方声明
  （`name_must_equal_dir`）——用户工具包允许不一致（分发拷贝即用）。

缓存：静态装配期解析——运行期零调用；本模块不进 prompt。
"""

from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass
from pathlib import Path

# 已登记的清单 kind（文件名 = kind；新 kind = 在此登记 + 调用方适配器）
KINDS = ("tool", "agent", "channel")

# kind 专属必填策略（缺 [kind] 节 / 缺 entry 是否失败）
_SECTION_REQUIRED = {"tool": True, "agent": False, "channel": False}
_ENTRY_REQUIRED = {"tool": True, "agent": False, "channel": False}


class ManifestError(ValueError):
    """清单契约校验失败（fail-visible——含原因、细节与文件路径）。

    属性：
        path: 清单文件路径
        reason: 一句话原因（稳定文本——告警/测试可断言）
        detail: 细节（TOML 解析原文/实际值等；"" = 无）
    """

    def __init__(self, path: str | Path, reason: str, detail: str = "") -> None:
        self.path = Path(path)
        self.reason = reason
        self.detail = detail
        text = f"{reason}: {detail}" if detail else reason
        super().__init__(f"{text}（清单: {self.path}）")


@dataclass(frozen=True)
class ManifestPack:
    """已校验的清单包（一个目录 = 一个资产）。

    字段：
        kind: "tool" | "agent" | "channel"（文件名决定）
        name: 资产 id（声明值或目录名——见模块契约）
        description: 稳定描述（缺省 ""）
        enabled: 是否启用（缺省 True；false 由调用方跳过）
        entry: 原始 entry 声明（"" = 未声明/不适用）
        entry_path: entry 解析后的绝对路径（kind 不适用时 None）
        entry_func: entry 函数名（"" = 未声明）
        section: kind 专属节（[tool]/[agent]/[channel]——原样，不解释）
        data: 整份 TOML 文档（agent 等 kind 的顶层兄弟节——[tools]/[hooks]）
        path: 清单文件路径
        directory: 包目录
        dir_name: 目录名（name 规则校验用）
    """

    kind: str
    name: str
    description: str
    enabled: bool
    entry: str
    entry_path: Path | None
    entry_func: str
    section: dict
    data: dict
    path: Path
    directory: Path
    dir_name: str


def kind_of(path: str | Path) -> str:
    """清单文件名 → kind（`tool.toml` → "tool"；未登记 → ManifestError）。"""
    p = Path(path)
    kind = p.stem.lower()
    if kind not in KINDS:
        raise ManifestError(
            p, f"未知清单类型 {kind!r}",
            f"清单文件名决定 kind（可用: {'/'.join(KINDS)}——如 tool.toml）")
    return kind


def _resolve_name(section: dict, dir_name: str, path: Path,
                  name_must_equal_dir: bool) -> str:
    """name 解析（声明值或目录名；非法声明 fail-visible）。"""
    raw = section.get("name")
    if raw is None:
        name = dir_name
    elif not isinstance(raw, str):
        raise ManifestError(path, "name 非法（应为字符串）", f"实际: {raw!r}")
    else:
        name = raw.strip()
        if not name:
            raise ManifestError(
                path, "name 非法（声明为空）",
                "删除 name 字段即按目录名（静默回退已移除）")
    if name_must_equal_dir and name != dir_name:
        raise ManifestError(
            path, "name 必须等于目录名", f"{name!r} != {dir_name!r}")
    return name


def _resolve_description(section: dict, path: Path) -> str:
    """description 解析（缺省 ""；非字符串 fail-visible）。"""
    raw = section.get("description")
    if raw is None:
        return ""
    if not isinstance(raw, str):
        raise ManifestError(
            path, "description 非法（应为字符串）", f"实际: {raw!r}")
    return raw


def _resolve_enabled(section: dict, path: Path) -> bool:
    """enabled 解析（缺省 True；非布尔 fail-visible——不静默放行）。"""
    raw = section.get("enabled")
    if raw is None:
        return True
    if not isinstance(raw, bool):
        raise ManifestError(
            path, "enabled 非法（应为布尔 true/false）", f"实际: {raw!r}")
    return raw


def _resolve_entry(kind: str, section: dict, path: Path
                   ) -> tuple[str, Path | None, str]:
    """entry 解析（kind=tool 必填；格式 fail-visible）。

    格式 `"路径.py:函数名"`——相对清单目录解析（包内自包含——分发拷贝
    即用）；绝对路径与 `~` 前缀可用。用 rpartition 从右侧切分（Windows
    盘符 `C:\\...` 不被破坏）。

    **文件存在性不在此校验**（分层）：由加载步骤（`registrar_from_pack`）
    检查——`enabled=false` 的包应能跳过而不被坏 entry 阻塞（旧行为保持）。
    """
    raw = section.get("entry")
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        if _ENTRY_REQUIRED[kind]:
            raise ManifestError(
                path, f"[{kind}] 缺 entry",
                '格式 "路径.py:函数名"（相对清单目录）')
        return "", None, ""
    if not isinstance(raw, str):
        raise ManifestError(
            path, "entry 非法（应为字符串）", f"实际: {raw!r}")
    entry = raw.strip()
    file_part, sep, func_name = entry.rpartition(":")
    if not sep or not file_part or not func_name or not file_part.endswith(".py"):
        raise ManifestError(
            path, 'entry 格式应为 "路径.py:函数名"', f"实际: {entry!r}")
    entry_path = Path(os.path.expanduser(file_part))
    if not entry_path.is_absolute():
        entry_path = path.parent / entry_path
    return entry, entry_path, func_name


def load_manifest(path: str | Path, *,
                  name_must_equal_dir: bool = False,
                  env=None, missing: str = "warn") -> ManifestPack:
    """加载并校验清单包（唯一入口——所有 kind 同契约）。

    Args:
        path: 清单文件（`<包目录>/<kind>.toml`）
        name_must_equal_dir: 声明 name 时必须等于目录名（产品包策略；
            用户工具包保持 False——允许任意 id）
        env: 环境映射（None = os.environ；传入 Mapping 时只读该映射）
        missing: 缺失变量策略（warn 默认保留原样 / error / ignore）

    清单字符串字段统一走 env resolver（headers 子树保持模板；typed 仅
    env-origin 已知字段）。
    """
    p = Path(path)
    if not p.exists():
        raise ManifestError(p, "清单文件不存在")
    if not p.is_file():
        raise ManifestError(p, "清单路径不是文件")
    kind = kind_of(p)

    try:
        with open(p, "rb") as f:
            data = tomllib.load(f)
    except tomllib.TOMLDecodeError as exc:
        raise ManifestError(p, "清单解析失败", str(exc)) from exc
    except OSError as exc:
        raise ManifestError(p, "清单读取失败", str(exc)) from exc
    if not isinstance(data, dict):  # tomllib 恒 dict——防御（教学：契约不靠假设）
        raise ManifestError(p, "清单内容非法", "顶层应为 TOML 表")

    from deeparche.orch.providers import resolve_env_tree
    from deeparche.product.orch.config import MANIFEST_FIELD_TYPES
    resolved = resolve_env_tree(
        data, where=f"清单 {p.name}", env=env, missing=missing,
        typed=MANIFEST_FIELD_TYPES)
    data = resolved if isinstance(resolved, dict) else data

    section_raw = data.get(kind)
    if section_raw is None:
        if _SECTION_REQUIRED[kind]:
            raise ManifestError(p, f"清单缺 [{kind}] 节")
        section: dict = {}
    elif not isinstance(section_raw, dict):
        raise ManifestError(
            p, f"[{kind}] 节非法（应为表）", f"实际: {section_raw!r}")
    else:
        section = section_raw

    dir_name = p.parent.name
    name = _resolve_name(section, dir_name, p, name_must_equal_dir)
    description = _resolve_description(section, p)
    enabled = _resolve_enabled(section, p)
    entry, entry_path, entry_func = _resolve_entry(kind, section, p)

    return ManifestPack(
        kind=kind, name=name, description=description, enabled=enabled,
        entry=entry, entry_path=entry_path, entry_func=entry_func,
        section=section, data=data, path=p, directory=p.parent,
        dir_name=dir_name,
    )
