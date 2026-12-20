# Cloudflare 定时同步

完整流程已集中在 [GitHub 与 Cloudflare 部署指南](deployment.md)。首次部署先完成 GitHub 私有仓库的手动验收。

- [在 GitHub 创建仅限私有仓库的令牌](deployment.md#worker)
- [A 路线：网页创建 Worker、粘贴代码、配置密钥和 Cron](deployment.md#dashboard)
- [B 路线：用 Wrangler 命令行部署](deployment.md#cli)
- [检查预演](deployment.md#cfcheck) · [切换正式模式](deployment.md#switch)
- [暂停、回退、换令牌与仓库更名](deployment.md#ops)
- [按错误现象排查](deployment.md#faq)

Worker 仅调度私有仓库，不在 Cloudflare 保存 QQ 或 Blackboard 凭据。两条路线选一条即可。每次部署核对 `GH_REPOSITORY`。网页路线在变量列表将 `SYNC_MODE` 改为 `apply` 并部署，命令行路线发布正式版时传入 `--var SYNC_MODE:apply`。
