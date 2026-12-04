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

## 发行方式

- 源码：从官方公开仓库获取。
- 版本与发行说明：GitHub Releases（对应 Git tag）。
- 公网 PyPI：通过上述项目页发布；版本以 PyPI 与 Git tag / GitHub Release 为准。

## 公网发布守卫

- 内部版本默认只进入内网渠道；内部版本不创建 GitHub Release。
- 公网 GitHub Release 的说明必须包含精确标记 `[public-release]`。
- 公网发布仍必须经过 `pypi` GitHub Environment 人工审批。
- 手动公网发布必须选择 `target=pypi` 并显式确认 `confirm_public_release=true`。
- 无标记的 Release 或未确认的手动请求不会进入 production 发布 job。

## 官方仓库

https://github.com/MG5921MY/deeparche
