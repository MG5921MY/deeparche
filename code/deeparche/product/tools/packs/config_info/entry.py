"""config_info —— 配置说明书查询工具（产品 pack；W1-1a 迁注册 · W1-1c 迁实现）。

迁入理由：此前它在 `product/tools/registry.py` 里**内联注册且在总闸之外**——
`[tools] product_packs=false` 时它仍在，与文档口径「总闸 → 全部不加载」不一致。
迁入后受总闸管辖（`product_packs=false` ⇒ 说明书一并消失），属**期望语义**
（说明书是产品资产）——发行说明须记这一条行为变更。

自包含（W1-1c 2026-10-06）：**清单 + 入口 + 实现都在本包内**——实现 = 同目录
`config_info_tool.py`（本次自 `product/tools/` 移入），无包外实现引用。

同目录兄弟模块为什么可 import：`tools_loader` 加载 entry 时把**包目录临时插入
`sys.path`**（`product/orch/tools_loader.py::registrar_from_pack`）。该窗口
**只覆盖 `exec_module`** ⇒ 兄弟模块必须在**模块顶层**导入；放进 `register()`
（调用期——窗口已关）做延迟导入会 ImportError。

实现侧依赖全是**包外绝对** import（`core.tools` / `orch.subagent` 产品契约面 /
`product/assets/example_assets.py`——产品级共享位）⇒ 方向恒为 pack → 产品
核心，**不产生产品核心反向依赖 pack**。模块导入零副作用（tools_loader 契约）。
"""
from __future__ import annotations

from config_info_tool import register_config_info_tool


def register(registry, *, work_dir: str,
             tools_config: dict | None = None) -> None:
    """注册 config_info（pack 契约——register(registry, *, work_dir)）。"""
    register_config_info_tool(registry, work_dir=work_dir)
