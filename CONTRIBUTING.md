# 贡献指南

DeepArche 当前为 **0.x developer preview**：开发期采用零兼容策略，旧路径直接删除，不维护双轨或兼容层。提交前请先确认改动符合当前架构与边界。

## 环境

- **Python 3.12.9**（见仓库 `.python-version`）。
- 使用 [uv](https://docs.astral.sh/uv/) 管理虚拟环境与依赖：

```powershell
uv sync
```

包声明 `requires-python >=3.10`，`ruff` 的 `target-version` 为 `py310`；提交的生产代码应保持 Python 3.10 可导入性，开发与验证环境固定为 3.12.9。

## 测试

公开检出（不含依赖内部任务、审阅记录与私有工具链的检查）：

```powershell
uv run python code/deeparche/scripts/run_all_tests.py --public
```

提交前至少运行与改动相关的测试；不要用复跑掩盖偶发失败，也不要通过修改测试或降低断言来让结果变绿。

## 代码与文档

- 保持依赖方向：`core → llm → orch / builtin → product`；平台层不得反向依赖产品层。
- 遵循现有代码风格。静态检查使用项目最小规则集：

```powershell
uv run ruff check code
```

- 不手工修改生成物：`docs/feature_tree.html` 与 `code/deeparche/docs/feature_tree.html` 由 `code/deeparche/scripts/gen_feature_tree.py` 生成；完整功能以生成物为准。
- 文档与代码冲突时，以当前代码和测试为唯一真源。
- 新增或修改公开文档时，保持公开面边界：不写入内部任务、审阅记录、私有工具链、内部网络地址或个人绝对路径。

## 提交约定

- 一个任务或一个主题一个提交；提交信息使用**中文**，写清范围与动机。
- 提交前运行 `git diff --check`，避免空白错误。
- **不要提交** `.env`、密钥、token、真实凭证、私有路径或个人绝对路径；本地运行数据（`.deeparche/`、会话与快照）已在忽略规则中。
- 公开仓库的提交不得包含内部目录或私有文档内容；公开面文件以维护者的公开面允许清单为准。
- 不为了兼容旧路径新增第二套实现；删除旧路径时同步更新活跃引用。

## 发布

- 版本通过 Git tag / GitHub Release 表示。
- PyPI 发布状态以 [PyPI 项目页](https://pypi.org/project/deeparche/) 为准；
  详见 [`RELEASE_POLICY.md`](RELEASE_POLICY.md)。

## 安全问题与行为规范

- 不要在公开 issue 中披露漏洞细节；报告方式见 [`SECURITY.md`](SECURITY.md)。
- 参与讨论即表示同意遵守 [`CODE_OF_CONDUCT.md`](CODE_OF_CONDUCT.md)。

## 许可证

本项目使用 Apache License 2.0，见 [`LICENSE`](LICENSE)。提交贡献即表示同意你的贡献以该许可证发布。
