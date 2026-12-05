# 安全策略

## 支持版本

当前维护 **0.x** 开发预览线。旧版本不承诺安全修复；修复通常进入最新 0.x 版本。

## 报告漏洞

**不要在公开 issue、讨论区或 Pull Request 中披露漏洞细节。**

请通过以下渠道私下报告：

- 公开仓库的 Security Advisory 入口：
  https://github.com/MG5921MY/deeparche/security/advisories/new

仓库不公布安全邮箱地址；请勿向任何未经验证的第三方地址发送凭证或漏洞细节。

报告中请尽量包含：

- 受影响的版本、提交或配置；
- 复现步骤与最小示例；
- 影响范围与可能的攻击条件；
- 必要的日志或截图（先移除 token、密钥与个人信息）。

## 处理方式

维护者确认后会评估影响、修复方案与披露时间；修复发布前请保持私下沟通。本项目不承诺固定响应时限，按可用资源尽力处理。

## 安全边界

- 仓库不会主动索要真实 token、API key、私钥或用户数据；请勿在 issue、PR、日志或示例中提交真实凭证。
- PyPI/Release 发布状态以 PyPI 项目页与 GitHub Release 为准；
  源码公开或 CI 通过不等于某个版本已发布。
- 版本与安全修复通过 Git tag / GitHub Release 表示；详见 [`RELEASE_POLICY.md`](RELEASE_POLICY.md)。
