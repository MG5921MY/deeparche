"""
Hook 配置级加载器（2026-08-16——A2：配置级 hook 注册通道）。

设计（维护现有设计语言——零新依赖、教学友好）：
- 来源：toml `[hooks]` 节（全局）与 agents/<name>/agent.toml 的
  `[agent] hooks` 字段（智能体级）——spec 格式 `"路径.py:类名"`
  （路径相对 work_dir；绝对路径亦可用）
- 加载：importlib 按文件路径加载（不依赖包结构——单文件即 hook）
- 校验：类必须继承 AgentHook（教学定位——契约显式）；实例化无参
- **失败即显式报错（ValueError）**：hook 是用户显式声明的代码资产——
  静默跳过会让用户以为生效（最坏结果）；报错让装配失败、问题可见
- 缓存红线：hook 不触碰 system 消息组装（加载/实例化与提示词无关）

安全说明（文档明示）：hook = 执行用户代码——与用户自己写程序等价。
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from deeparche.core.hooks import AgentHook

# 全局 [hooks] 节键 + agent.toml [agent] 节键（单一权威）
TOML_HOOKS_KEY = "hooks"


def load_hooks(specs: list[str], work_dir: str) -> list[AgentHook]:
    """按 spec 清单加载 hook 实例（顺序即执行顺序）。

    Args:
        specs: ["hooks.py:MyHook", ...]（路径相对 work_dir）
        work_dir: 工作目录（相对路径解析基准）

    Returns:
        AgentHook 实例列表（与 specs 同序）

    Raises:
        ValueError: 格式非法 / 文件不存在 / 类未继承 AgentHook /
            实例化失败——显式报错（装配失败而非静默失效）
    """
    hooks: list[AgentHook] = []
    for spec in specs:
        if not isinstance(spec, str) or ":" not in spec:
            raise ValueError(
                f"[hooks] spec 格式应为 \"路径.py:类名\"（如 "
                f"\"hooks.py:MyHook\"）——实际: {spec!r}")
        file_part, class_name = spec.rsplit(":", 1)
        if not file_part.endswith(".py") or not class_name:
            raise ValueError(
                f"[hooks] spec 格式应为 \"路径.py:类名\"——实际: {spec!r}")

        path = Path(file_part)
        if not path.is_absolute():
            path = Path(work_dir) / path
        if not path.exists():
            raise ValueError(f"[hooks] 文件不存在: {path}")

        module_name = f"_dach_hook_{abs(hash(str(path)))}"
        spec_obj = importlib.util.spec_from_file_location(module_name, path)
        if spec_obj is None or spec_obj.loader is None:
            raise ValueError(f"[hooks] 无法加载模块: {path}")
        module = importlib.util.module_from_spec(spec_obj)
        # 注册到 sys.modules（允许 hook 内部相对导入）
        sys.modules[module_name] = module
        try:
            spec_obj.loader.exec_module(module)
        except Exception as exc:
            del sys.modules[module_name]
            raise ValueError(f"[hooks] 模块执行失败 {path}: {exc}") from exc

        cls = getattr(module, class_name, None)
        if cls is None:
            del sys.modules[module_name]
            raise ValueError(f"[hooks] 类不存在: {spec!r}（{path}）")
        if not (isinstance(cls, type) and issubclass(cls, AgentHook)):
            del sys.modules[module_name]
            raise ValueError(
                f"[hooks] {class_name} 必须继承 AgentHook（六方法契约 + "
                f"控制流异常语义）——实际: {cls}")
        try:
            instance = cls()
        except Exception as exc:
            del sys.modules[module_name]
            raise ValueError(
                f"[hooks] {class_name} 实例化失败（应支持无参构造）: {exc}") from exc
        if not isinstance(instance, AgentHook):
            del sys.modules[module_name]
            raise ValueError(f"[hooks] {class_name} 实例不是 AgentHook: {instance!r}")
        hooks.append(instance)
    return hooks
