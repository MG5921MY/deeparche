# 发布策略（Release Policy）

> 状态：生效中
> 适用范围：本仓库的版本标识与发行

## 版本标识

- 版本由 Git tag 与 GitHub Release 表示。
- 包版本以 `code/deeparche/__init__.py::__version__` 为单一来源。
- 本文不固定描述当前版本号；以最新 Git tag / GitHub Release 为准。

## 当前发布状态

- 公网 PyPI 已发布；具体版本与文件以 PyPI 项目页为准。
- 产品档：https://pypi.org/project/deeparche/
- 平台档：https://pypi.org/project/deeparche-platform/
- 当前版本 0.50.10 已通过 GitHub Release + Trusted Publishing 自动发布。

## 发行方式

- 源码：从官方公开仓库获取。
- 版本与发行说明：GitHub Releases（对应 Git tag）。
- 公网 PyPI：GitHub Actions 自动构建与发布；版本以 PyPI 与 Git tag / GitHub Release 为准。
- 正常发布**不执行**本地 `publish_public.py`，也不使用长期 `PUBLIC_PYPI_TOKEN`。

## 公网发布守卫

- 内部版本默认只进入内网渠道；内部版本不创建 GitHub Release。
- 公网 GitHub Release 的说明必须包含精确标记 `[public-release]`。
- 公网 Release 发布后，`.github/workflows/publish.yml` 自动构建两档 wheel + sdist。
- 生产 PyPI 发布必须经过 `pypi` GitHub Environment 人工审批；上传使用 GitHub OIDC Trusted Publishing。
- 人工审批前必须确认 Public CI 为绿；CI 失败时不得审批。
- `workflow_dispatch` 仅保留为 TestPyPI 验证或应急手动入口：
  - `pypi` 需要 `target=pypi` 且显式 `confirm_public_release=true`；
  - `testpypi` 只允许手动 `target=testpypi`。
- 无 `[public-release]` 的 Release，或未确认的 `workflow_dispatch`，不会进入 production 发布 job。

## 官方仓库

https://github.com/MG5921MY/deeparche
