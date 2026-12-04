"""
deeparche.product.tools —— 产品工具管理器/注册器（产品的一部分，不是独立产品）。

角色边界：
- 本包：**产品内部工具管理器/注册器**——在平台通用工具（`builtin/registry.py`）
  之上注入产品约定，并发现/注册产品内置与用户工具包；
- `product/tools/packs/`：**产品内置工具包**（真正的产品工具，固定命名空间、
  产品绑定更深，可做整合适配）；
- 用户工具包：**产品外部工具**——与 packs 同一 `tool.toml` +
  `entry.py:register` 契约，区别是运行时由 `[tools] paths` 发现、命名空间由
  用户声明；
- `builtin/registry.py` / `builtin/*`：**平台工具管理器/平台通用工具**，
  无 `.deeparche` 约定。

`product/tools` 不是额外工具，`packs` 不是工具基础设施；产品适配不得削减
现有工具能力，也不得限制未来工具包。
"""
