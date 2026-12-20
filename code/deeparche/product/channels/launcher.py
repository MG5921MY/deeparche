"""薄渠道 Launcher：只做发现后的工厂激活与 Display 生命周期。

职责边界（E5 / DEC-000126 D4、DEC-000127 N2）：
- 只 import `entry` factory（activate 时），不代理业务 API；
- 只传递 harness 公共面（`HarnessService`）与 process 初始化的
  `SessionHandle`；不持有/不暴露 `ProductRuntime`；
- 只 start/stop Display，不创建/关闭 runtime，不安装/卸载 channel tools
  （工具生命周期归 `product.process`）；
- 不实现 session/queue/approval/event/tool 业务。
"""

from __future__ import annotations

import importlib
import importlib.util
import os
import uuid
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Protocol, runtime_checkable

from deeparche.product.config_path import channel_config_dir

from .contract import (
    APPROVAL_PRESENTERS,
    ChannelCapabilities,
    ChannelDescriptor,
    ChannelSpec,
)
from .registry import ChannelRegistry


class ChannelLaunchError(RuntimeError):
    """渠道工厂/Display 启动失败（可见，不激活半成品）。"""


@dataclass(frozen=True)
class ChannelContext:
    """传给 Display 的公共上下文（harness 公共面 + 会话句柄）。

    `harness` 是 `product.harness.HarnessService` 公共面；`session` 是
    process 在启动阶段取得的 `SessionHandle`。渠道的 turn/command/event/
    approval 能力一律经这两者使用，不直接持有 `ProductRuntime`。

    `config` 是激活方**显式传入**的 dict（Launcher 不读文件/不注入）；
    `config_dir` 是激活时计算的渠道私有配置目录快照（DEC-000137）：
    平台只提供路径，渠道自行管理该目录下的文件/子目录/格式——不自动
    loader、不自动创建、不读取/解析任何配置内容。

    `approval_presenter` / `approval_policy` / `can_decide` 只是**传递声明**：
    Launcher 不决定审批、不解析 auto、不创建 pending。
    """

    harness: Any
    session: Any
    config: dict
    capabilities: ChannelCapabilities
    descriptor: ChannelDescriptor
    config_dir: Path
    approval_policy: dict | str | None = field(default_factory=dict)
    approval_presenter: str = "local"
    can_decide: bool = True


@runtime_checkable
class Display(Protocol):
    """展示层最小生命周期（UI/transport 由 Display 自己实现）。"""

    def start(self) -> None: ...

    def stop(self) -> None: ...


class ChannelLauncher:
    """发现后的薄启动器：factory -> Display -> start/stop（不碰 runtime）。"""

    def __init__(self, harness: Any, registry: ChannelRegistry | None = None) -> None:
        self.harness = harness
        self.registry = registry
        self._active: dict[str, Any] = {}

    def activate(self, descriptor: ChannelDescriptor | ChannelSpec | str,
                 config: dict | None = None,
                 approval_policy: dict | str | None = None,
                 approval_presenter: str = "local",
                 can_decide: bool = True, *,
                 session: Any) -> Any:
        desc = self._resolve(descriptor)
        if not desc.enabled:
            raise ChannelLaunchError(f"渠道已禁用（enabled=false）: {desc.name!r}")
        if not desc.entry:
            raise ChannelLaunchError(f"渠道缺少 entry 工厂: {desc.name!r}")
        module_name, sep, factory_name = str(desc.entry).partition(":")
        if not sep or not module_name or not factory_name:
            raise ChannelLaunchError(
                f"渠道 entry 格式非法（期望 module:factory）: {desc.entry!r}")
        if desc.name in self._active:
            raise ChannelLaunchError(f"渠道已激活: {desc.name!r}")
        presenter = str(approval_presenter or "local").strip().lower()
        if presenter not in APPROVAL_PRESENTERS:
            raise ChannelLaunchError(
                f"未知 approval_presenter {approval_presenter!r}——"
                f"可选：{' / '.join(APPROVAL_PRESENTERS)}")
        if presenter not in desc.capabilities.approval_presenters:
            raise ChannelLaunchError(
                f"渠道 {desc.name!r} 不支持 approval_presenter={presenter!r}"
                f"（声明：{desc.capabilities.approval_presenters!r}）")
        if module_name.endswith(".py"):
            base = (desc.path.parent if desc.path is not None else
                    Path.cwd()).resolve()
            entry_path = Path(module_name)
            if not entry_path.is_absolute():
                entry_path = base / entry_path
            try:
                entry_path.resolve().relative_to(base)
            except ValueError as exc:
                raise ChannelLaunchError(
                    f"渠道 entry 文件越界（必须位于渠道包内）: {module_name!r}"
                    f"（base={base}）") from exc

        config_dir = channel_config_dir(
            desc.name, work_dir=self._config_work_dir())

        display = None
        try:
            factory = self._load_factory(desc, module_name, factory_name)
            context = ChannelContext(
                harness=self.harness,
                session=session,
                config=dict(config or {}),
                capabilities=desc.capabilities,
                descriptor=desc,
                config_dir=config_dir,
                approval_policy=({} if approval_policy is None else
                                 (dict(approval_policy)
                                  if isinstance(approval_policy, dict)
                                  else approval_policy)),
                approval_presenter=presenter,
                can_decide=bool(can_decide),
            )
            display = factory(context)
        except Exception as exc:  # noqa: BLE001
            raise ChannelLaunchError(
                f"渠道工厂失败 {desc.name!r}（{desc.entry}）: "
                f"{type(exc).__name__}: {exc}") from exc

        if display is None or not callable(getattr(display, "start", None)) \
                or not callable(getattr(display, "stop", None)):
            raise ChannelLaunchError(
                f"渠道工厂返回值不是 Display（需要 start/stop）: {desc.name!r}")

        try:
            display.start()
        except Exception as exc:  # noqa: BLE001
            try:
                display.stop()
            except Exception:  # noqa: BLE001
                pass
            raise ChannelLaunchError(
                f"Display 启动失败 {desc.name!r}: "
                f"{type(exc).__name__}: {exc}") from exc

        self._active[desc.name] = display
        return display

    def stop(self, display: Any) -> None:
        """停止 Display（runtime/tools 生命周期归 product.process）。"""
        if display is None:
            return
        name = next((n for n, active in self._active.items()
                     if active is display), None)
        try:
            display.stop()
        finally:
            if name is not None:
                self._active.pop(name, None)

    def stop_all(self) -> None:
        for display in list(self._active.values()):
            self.stop(display)

    def active(self) -> dict[str, Any]:
        return dict(self._active)

    def _config_work_dir(self) -> str:
        """配置来源判定工作区：`harness.work_dir`；缺失/非法退 cwd。

        合法 = 非空字符串（`HarnessService` 构造时已归一化为绝对路径）。
        `None` / 空串 / 非字符串不做强转或猜测——明确退到当前进程 cwd；
        路径本身仍由 `channel_config_dir` 按 `source_dir` 单源派生。
        """
        work_dir = getattr(self.harness, "work_dir", None)
        if isinstance(work_dir, str) and work_dir.strip():
            return work_dir
        return os.getcwd()

    def _load_factory(self, desc: ChannelDescriptor, module_name: str,
                      factory_name: str) -> Any:
        if module_name.endswith(".py"):
            base = desc.path.parent if desc.path is not None else Path.cwd()
            path = Path(module_name)
            if not path.is_absolute():
                path = base / path
            spec = importlib.util.spec_from_file_location(
                f"_deeparche_channel_{desc.name}_{uuid.uuid4().hex}", path)
            if spec is None or spec.loader is None:
                raise ImportError(f"无法加载渠道 entry 文件: {path}")
            module = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(module)
        else:
            module = importlib.import_module(module_name)
        return getattr(module, factory_name)

    def _resolve(self, descriptor: ChannelDescriptor | ChannelSpec | str
                 ) -> ChannelDescriptor:
        if isinstance(descriptor, str):
            if self.registry is None:
                raise ChannelLaunchError("按名激活需要 ChannelRegistry")
            found = self.registry.get(descriptor)
            if found is None:
                raise ChannelLaunchError(
                    f"渠道未注册: {descriptor!r}")
            return found
        if isinstance(descriptor, ChannelDescriptor):
            return descriptor
        if isinstance(descriptor, ChannelSpec):
            return ChannelDescriptor(spec=descriptor, origin="registered")
        raise TypeError(f"不支持的渠道描述类型: {type(descriptor)!r}")


__all__ = [
    "ChannelContext",
    "ChannelLaunchError",
    "ChannelLauncher",
    "Display",
]
