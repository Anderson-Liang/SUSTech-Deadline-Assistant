# Cloudflare 定时同步

完整流程已集中在 [GitHub 与 Cloudflare 部署指南](deployment.md)。首次部署先完成 GitHub 私有仓库的手动验收。

- [创建令牌、配置目标、预演并切换正式模式](deployment.md#worker)
- [暂停、回退、换令牌与仓库更名](deployment.md#ops)
- [按错误现象排查](deployment.md#faq)

Worker 仅调度私有仓库，不在 Cloudflare 保存 QQ 或 Blackboard 凭据。每次重新部署时核对 `GH_REPOSITORY`，正式模式需显式传入 `--var SYNC_MODE:apply`。
