"""
deeparche.product.assets —— 产品级共享资产索引（被 orch / tools / packs 共同向下依赖）。

职责：集中回答"有哪些配置示例资产、在哪、叫什么、有哪些节/键、`deeparche config init`
把它们落到哪"——资产目录 + 从资产文本**机械派生**的节/键索引 + topic 检索。

消费方（共用同一份目录，不得各自维护）：
- `product/orch/actions/config.py`（`deeparche config init` 生成/落位/列出示例）；
- `product/orch/config.py`（`EXAMPLE_MAIN` / `EXAMPLE_PERMISSIONS` + `locate_by_name`）；
- `product/tools/packs/config_info/**`（配置说明书查询）；
- `tests/test_config_info.py`（守卫：init 产出 ⊇ 说明书能查）。

边界：本包是**被消费者向下依赖**的产品共享子包——不得 import
`product/tools/**`、不得 import `product/orch/**`（反向依赖消费者禁止）；
实现只用 stdlib（`re` / `tomllib` / `dataclasses` / `pathlib`）+ 包定位
（`import deeparche` 取包根）。

公共面：`example_assets`（示例资产定位器）。
"""
