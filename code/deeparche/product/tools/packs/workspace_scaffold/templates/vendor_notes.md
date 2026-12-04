# vendor 模式说明（deeparche 源码随项目）

本目录由 `workspace_scaffold(mode="vendor", scaffold="full")` 生成。

## 复制范围（约定子集）

```
vendor/deeparche/__init__.py
vendor/deeparche/{core,llm,orch,builtin,product}/     # 运行时代码
vendor/deeparche/deeparche.example.toml               # 配置参考
vendor/deeparche/CONTRACT.md                          # 公共契约清单
```

未复制：`tests/` `scripts/` `examples/` `docs/` `.ruff_cache/` `__pycache__/`
`*.pyc`（需要时从发行包/仓库另行获取）。

## 怎么用

```bash
# 让 import deeparche 解析到 vendored 副本（在项目入口最前面）：
PYTHONPATH=vendor python main_agent.py "你好"
# 或在代码中显式加路径：
#   import sys; sys.path.insert(0, "vendor")
```

## 升级（重要）

- 重新生成：用 `workspace_scaffold(mode="vendor", overwrite=true)` 覆盖为
  当前安装版本（**会覆盖你对 vendor 源码的本地修改**）；
- 手工合并：从新版本复制变更文件并自行 diff（推荐先把本地修改提交 git）。

## 守卫与风险（必读）

- vendor 副本**不参与** deeparche 自身的守卫/检查（依赖检查、契约守卫、
  功能树一致性——那些以本仓库为准）；你的项目需自建对应检查；
- 本地魔改内核会与上游演进冲突——把改动限制在最小面（优先用扩展点：
  工具/hooks/预设，而不是改内核）；
- 版本混杂风险：`vendor/deeparche` 与环境中 `pip show deeparche` 可能
  不一致——以 `PYTHONPATH` 实际解析结果为准（`python -c "import deeparche;
  print(deeparche.__file__, deeparche.__version__)"`）。
