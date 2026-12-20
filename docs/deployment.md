# SUSTech Deadline Assistant 部署指南

从南科大 Blackboard 的个人日历订阅读取作业，按北京时间筛选，在 QQ 日历建立日程。手机通过 CalDAV 查看结果。只用 GitHub 就能关机同步。若希望由 Cloudflare 主动发起任务，再完成第 6 节。

[准备](#prepare) · [私有仓库](#repo) · [数据源与日历](#sources) · [配置清单](#settings) · [首次同步](#first) · [Cloudflare](#worker) · [日常运维](#ops) · [故障排查](#faq)

> **隐私边界**　只在你自己的私有仓库中配置真实账号。能读取该仓库的人可能看见课程映射、状态分支和运行记录。能够修改工作流的人可能让新代码读取凭据。请控制协作者权限，审查每次工作流改动，遵守学校和日历服务的使用规定。若不允许云端处理课程数据，请停在离线演示。

<a id="prepare"></a>
## 1. 准备环境

| 用途 | 需要准备 |
| --- | --- |
| GitHub 定时同步 | GitHub 账号、可使用 Actions 的私有仓库、Blackboard 个人 ICS 订阅、专用 QQ 邮箱及 CalDAV 授权码 |
| 本机发现日历、核对截止时间 | Git、Python 3.11 或更新版本，Python 代码只用标准库 |
| 可选的 Cloudflare 主调度 | Cloudflare Workers 账号、Node.js 24 与 npm、仅授权一个仓库的 GitHub 细粒度令牌 |
| 可选的课程名补全 | Windows、Edge、Git Credential Manager 和当前用户的 Python 环境 |

以下命令使用 PowerShell，均从仓库根目录执行。若系统只提供 `python3`，在命令中替换 `python`。不要在共享终端、直播或公开 CI 日志里操作真实凭据。

<a id="repo"></a>
## 2. 从模板创建私有仓库

1. 打开[公开模板](https://github.com/Anderson-Liang/SUSTech-Deadline-Assistant)，选择 **Use this template → Create a new repository**。选择自己的账号，仓库名例如 `my-ddl`，可见性选 **Private**，只复制默认分支。公开 Fork 无法用于个人同步。参见 [GitHub 模板说明](https://docs.github.com/en/repositories/creating-and-managing-repositories/creating-a-repository-from-a-template)。
2. 在新仓库确认锁形标识和 **Private**，默认分支为 `main`。打开 Actions，若有启用提示，先审阅工作流再启用。Settings → Actions → General 需要允许 GitHub 官方 `actions/checkout`。组织策略须允许同步任务声明 `contents: write` 和 `actions: read`，以维护独立状态分支和查询历史。无需给全仓库默认令牌开写权限。
3. 克隆你自己的仓库。下面的 `YOUR_LOGIN` 和 `my-ddl` 要替换为实际账号和仓库名。

```powershell
git clone https://github.com/YOUR_LOGIN/my-ddl.git
Set-Location my-ddl
git remote get-url origin
python --version
python -m unittest discover
python -m ddl_assistant --demo
```

演示用合成作业和考试，应看到 `mode=dry-run`、`create=2`、`errors=0`、`blackboard_qq_writes=0`。它不会验证真实账号。若测试失败，先解决环境或代码问题。

<a id="sources"></a>
## 3. 准备学期、订阅和专用 QQ 日历

### 3.1 学期配置

```powershell
Copy-Item config/semester.example.toml config/semester.local.toml -ErrorAction Stop
notepad config/semester.local.toml
```

仅首次复制，已有文件直接编辑。保存为 UTF-8 无 BOM。示例中的课程和日期均为虚构配置，请改成当前学期。

```toml
[semester]
id = "2027-spring"
starts_on = 2027-02-01
ends_on = 2027-07-31
timezone = "Asia/Shanghai"

[[courses]]
code = "CS304"
name = "软件工程"
aliases = ["Software Engineering"]
allowed_sender_addresses = []

[[courses]]
code = "MA101"
name = "数学分析"
aliases = ["Mathematical Analysis"]
allowed_sender_addresses = []
```

每门课一个 `[[courses]]`。至少一门课，课程代码唯一，学期 ID 和课程代码使用英文字母、数字、下划线或连字符。日期不加引号。不同课程避免共用别名。未使用邮件时保留空发件人列表。每学期同时更新本机文件与 GitHub 的 `DDL_SEMESTER_TOML`。

### 3.2 Blackboard

1. 登录[南科大 Blackboard](https://bb.sustech.edu.cn/)，打开日程表，找到导出或获取外部日历链接的入口。复制个人 **iCalendar / ICS 订阅链接**。若学校未开放该入口，请先向管理员确认。普通日程表页面、静态下载文件或登录跳转页无法用于云端定时拉取。
2. 若以 `webcal://` 开头，仅把前缀换为 `https://`。核实主机为 `bb.sustech.edu.cn`。在项目根目录用编辑器新建 `.env.blackboard`，只放这一行完整链接，不加引号、变量名或空格。链接相当于私密凭据，不要粘贴到 Issue、命令行或截图中。
3. 在本机核对真实作业，以下预览会在本机显示标题和时间。

```powershell
git check-ignore .env.blackboard config/semester.local.toml
python -m ddl_assistant --preview-blackboard
```

第一条应列出两个路径。后者会读本机学期配置和订阅。对照两三门课的原始通知，确认时间是提交截止而非开放时间，尤其注意跨日和 23:59。缺失课程名时可以先按作业原名同步。若没有任何可识别的 Gradebook 作业，请先检查学期和订阅，等有样本再初始化。不要上传校园密码或 Cookie。

### 3.3 QQ 日历和手机

1. 使用专用 QQ 邮箱，在邮箱设置中启用 CalDAV 服务，按服务提示生成客户端授权码。使用只给本项目写入的日历，避免与个人日程混放。
2. 本机交互执行 `python discover_qq.py`。输入完整 QQ 邮箱地址，按提示输入授权码，输入时不回显。命令只读，结果可能含私人路径。选中专用日历的完整 HTTPS **集合 URL**，不要只填 `https://dav.qq.com`，也不要猜路径。无法确认目标时先停止。
3. 在支持 CalDAV 的手机日历中添加账户，服务器使用 `dav.qq.com`，填邮箱和授权码，启用并勾选对应日历。不同系统入口可能不同，参见[华为日历说明](https://consumer.huawei.com/cn/support/content/zh-cn16080632/)。最终需分别核对 QQ 服务端和手机显示。

<a id="settings"></a>
## 4. 在 GitHub 填写配置

进入**自己的私有仓库** → Settings → Secrets and variables → Actions。分别在 Secrets 与 Variables 页选择 New repository secret / New repository variable。名称必须完全一致，值不加引号。详见 [GitHub Secrets](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets)。

| Repository secret | 填什么 |
| --- | --- |
| `DDL_SEMESTER_TOML` | 上述本机 TOML 文件全部正文，保留换行，不填文件名 |
| `BLACKBOARD_ICS_URL` | 第 3.2 节核对过的完整 HTTPS 链接 |
| `CALDAV_COLLECTION_URL` | 发现命令返回的专用日历集合 URL |
| `CALDAV_USERNAME` | 专用 QQ 邮箱完整地址 |
| `CALDAV_APP_PASSWORD` | QQ 客户端授权码，勿用账号登录密码 |

| Repository variable | 初始设置 | 何时开启 |
| --- | --- | --- |
| `DDL_DEDICATED_CALENDAR_CONFIRMED` | 确认专用集合后填 `1` | 云端只读检查日历也需要 |
| `DDL_BLACKBOARD_VERIFIED` | 核对过截止时间后填 `1` | 首次正式写入前必须确认 |
| `DDL_ENABLE_RESCHEDULES` | `0` | 想让同一作业改期时设 `1`，重新预演后再正式运行 |
| `DDL_ENABLE_SCHEDULE` | `0` | 手动正式验收后改为 `1`，启用自动写入 |
| `DDL_CLOUDFLARE` | `0` | 只有 Worker 预演通过后才改为 `1` |

不需要自行创建 `GITHUB_TOKEN` 或 `DDL_SYNC_STATE_TOKEN`。工作流使用 GitHub 自动签发的令牌。不要把 QQ、ICS、学期表或 GitHub 令牌写进 Variables。

**可选邮件来源**　建议先完成 Blackboard 验收。若获准使用 IMAP SSL，设置 Variables 中的 `DDL_IMAP_HOST` 和 `DDL_IMAP_FOLDER`，Secrets 中的 `DDL_IMAP_USERNAME` 和 `DDL_IMAP_SECRET`，并在每门课填写 `allowed_sender_addresses` 后更新 TOML Secret。四项一起设置，停用时全部移除。程序只读最近约 21 天的专用文件夹，仅核对 From 字段不能证明发件人身份。只接入经服务器规则核验的通知。先在关闭自动写入的状态下预演。监控以 Blackboard 为准，纯邮件部署不适用。

<a id="first"></a>
## 5. 初始化、预演、正式同步

打开 Actions → **DDL Assistant** → Run workflow，选择 `main`。每一步都等上一步结束，在 `sync` 作业的 **Apply only after acceptance** 步骤末尾查看 JSON。手动操作始终取消勾选 `cloudflare`。

| 顺序 | 只勾选这些选项 | 作用与验收 |
| --- | --- | --- |
| ① 首次初始化 | `initialize_sync_state` | 只读 QQ，在私有仓库建立 `blackboard-sync-state` 分支。应为 `mode=initialize-blackboard-sync-state`。空日历可出现 `creation_confirmed=0` |
| ② 预演 | 全不勾选 | `mode=dry-run`，核对 `create`、`update`、`review`，实际 QQ 写入应为 0 |
| ③ 正式执行 | `apply` | `mode=apply`，会在专用日历中写入。对照真实作业检查标题、时区、截止时间、手机显示和重复项 |
| ④ 定时运行 | 将 `DDL_ENABLE_SCHEDULE` 改为 `1` | 每小时第 17 分钟计划执行。看到 `DDL scheduled` 后检查最新运行，不需要本机开机 |

- 初始化需要至少一条可核对的 Blackboard 基线。已有状态时跳过初始化。不要把初始化与 `apply` 一起勾选，也不要通过删除分支排错。
- 如只想核对或改动既有作业，在预演和对应的正式执行中都加勾 `existing_only`，该选项不影响之后的定时任务。手动 `apply` 不受自动排程开关约束。
- 预演和正式执行均检查 `blackboard_source_read=1`、`errors=0`、`pending_confirmation=0`、`confirmation_errors=0`。`blackboard_candidates` 是候选数，`blackboard_qq_writes` 只统计成功回读的 Blackboard 新增或更新。没有变化时为 0 正常。`review` 大于 0 时逐条对照原始通知。切勿把任务绿色状态当作手机端已经同步的证明。
- 需要课程名时按 [Edge 补全指南](blackboard-edge.md) 安装本机扩展。上传开启后，`blackboard-course-map` 分支存储课程名和作业标识摘要。没装扩展或缺少映射时，工作流仍可使用 ICS。
- **到这里已完成 GitHub 独立部署。** 若不使用 Cloudflare，保持 `DDL_CLOUDFLARE=0`，直接阅读第 7 节。
<a id="worker"></a>
## 6. 可选的 Cloudflare 主调度

Worker 只通过 GitHub API 查询目标仓库及运行记录、发起 `ddl-sync.yml`。它没有公开 HTTP 入口，不需要域名，也不存放 Blackboard 或 QQ 凭据。实际读取和写入仍由 GitHub Actions 完成，仍消耗 Actions 用量。先完成第 5 节，保留 `DDL_ENABLE_SCHEDULE=1` 和 `DDL_CLOUDFLARE=0`。此时 GitHub 原生排程仍会正式同步。

### 6.1 创建最小权限的 GitHub 令牌

打开 [Fine-grained personal access token](https://github.com/settings/personal-access-tokens/new)，设置用途、有效期和私有仓库所属的 Resource owner。选 **Only select repositories**，仅选自己的私有仓库。Repository permissions 中设置 **Actions → Read and write**，保留自动提供的 Metadata 读取权限。无需 Contents 写权限。若组织要求审批，先等批准。

该令牌能调用本仓库其他工作流，请单独保管并记录过期日期。只在后续 `secret put` 的隐藏提示中粘贴。不要写入 `wrangler.toml`、GitHub 仓库、聊天或终端参数。参见 [GitHub 工作流 API](https://docs.github.com/en/rest/actions/workflows)。

### 6.2 登录并确认调度目标

```powershell
node --version
npm --version
npx wrangler@4.176.0 login
npx wrangler@4.176.0 whoami
node --test cloudflare/worker.test.mjs
notepad cloudflare/wrangler.toml
```

浏览器授权后核对账号。在 Cloudflare 控制台的 Workers & Pages 确认要用的 Worker 名称没有被其他项目占用。同名部署会更新已有 Worker。下方仅列出需要检查的配置，**保留文件其余内容**，不要重复添加同名节。

```toml
name = "my-ddl-scheduler"

[triggers]
crons = ["7,17 * * * *"]

[vars]
GH_REPOSITORY = "YOUR_LOGIN/my-ddl"
SYNC_MODE = "preview"
```

`GH_REPOSITORY` 必须替换为私有仓库的 `所有者/仓库名`，不带网址、`.git` 或分支。模板中该值为空，未配置会停止执行。不要修改 `main = "worker.mjs"`、`workers_dev = false` 和 `preview_urls = false`。Worker 拒绝公开仓库、仓库身份不符、默认分支非 `main` 和 API 重定向。

### 6.3 打包、部署预演、写入密钥

```powershell
npx wrangler@4.176.0 deploy --config cloudflare/wrangler.toml --dry-run
npx wrangler@4.176.0 deploy --config cloudflare/wrangler.toml
npx wrangler@4.176.0 secret put GH_TOKEN --config cloudflare/wrangler.toml
npx wrangler@4.176.0 secret list --config cloudflare/wrangler.toml
npx wrangler@4.176.0 deployments list --config cloudflare/wrangler.toml
```

第一条只打包，核对目标和模式再执行第二条。第三条按提示粘贴 GitHub 令牌。第四条只需确认绑定名 `GH_TOKEN`。从创建到写入密钥之间若恰好触发，Worker 会因配置不完整停止。参考 [Cloudflare Secrets](https://developers.cloudflare.com/workers/configuration/secrets/)。

在 Cloudflare → Workers & Pages → 对应 Worker → Settings 中检查 Cron Triggers 和变量。在 Observability 日志查看结果，或运行 `npx wrangler@4.176.0 tail --config cloudflare/wrangler.toml`，观察后按 Ctrl+C 退出。Cron 使用 UTC，新增或修改可能需要最长约 15 分钟传播，见 [Cloudflare Cron Triggers](https://developers.cloudflare.com/workers/configuration/cron-triggers/)。

等待 GitHub 私有仓库 Actions 出现 **DDL Cloudflare preview**，打开日志核对 `mode=dry-run`、`blackboard_source_read=1`、`errors=0`、`blackboard_qq_writes=0`。`dispatch accepted` 只表示 GitHub 接受了请求。若调度迟迟未出现，不要切换到正式模式。

### 6.4 切换正式模式

1. 在私有仓库 Variables 中设 `DDL_CLOUDFLARE=1`，保持 `DDL_ENABLE_SCHEDULE=1`。
2. 从相同目录向同一个 Worker 发布正式模式。`--var` 只覆盖本次部署，以后每次重新部署正式版都要带上该参数。省略时使用文件中的预演模式。

```powershell
npx wrangler@4.176.0 deploy --config cloudflare/wrangler.toml --var SYNC_MODE:apply
```

3. 核对下一次 **DDL Cloudflare apply** 的分支和提交版本，按第 5 节检查 `mode=apply`、读取、错误、回读和实际日程。第一次正式运行完成后，在 Actions → **DDL Sync Monitor** → Run workflow 手动核验，应看到 `status=verified`。在首条正式记录出现之前可能报告缺少记录。

| 每小时计划时刻 | 执行方式 |
| --- | --- |
| 第 07 分钟 | Worker 检查本小时第 07 分钟起的同模式运行，缺少记录则发起调度 |
| 第 17 分钟 | Worker 再检查一次。已失败、已取消或跳过的同模式运行会报错，不盲目重发 |
| 第 17 分钟 | GitHub 原生排程独立触发。Cloudflare 模式下，最近一次正式调度在 90 分钟内成功则跳过业务步骤，否则执行备用同步 |
| 第 52 分钟 | 监控检查最近一次主调度和摘要，超过 100 分钟没有新记录会报错 |

时间均为目标分钟，GitHub 可能延迟。Worker 不处理距该小时第 07 分钟已达 30 分钟的迟到事件。并发触发或 GitHub 记录延迟可见时仍可能多次触发，保留同步并发组和状态分支。监控依赖 GitHub 排程，无法独立覆盖 GitHub 整体中断。Cloudflare 模式下备用成功不会掩盖主调度异常。

<a id="ops"></a>
## 7. 日常运维

| 需求 | 操作 |
| --- | --- |
| 只用 GitHub | 先把 `DDL_CLOUDFLARE` 改回 `0`，保留 `DDL_ENABLE_SCHEDULE=1`，随后停用 Worker 的 Cron。核对下一次 `DDL scheduled` 业务摘要 |
| 暂停所有自动写入 | `DDL_ENABLE_SCHEDULE=0`，停用 Cloudflare Cron，检查是否有在途或排队任务。若曾单独开启合成测试，也移除 `DDL_SCHEDULED_PHASE` 或停用测试工作流。手动 `apply` 仍能写入 |
| 更换令牌 | 创建同等范围的新令牌，再运行 `secret put GH_TOKEN`。核对下一次调度后撤销旧令牌。怀疑泄露时先撤销再补发 |
| 更换学期 | 先暂停，更新本机 TOML 和 GitHub Secret，刷新可选课程映射，重新预演。保留原日历及状态分支。旧版跨学期标识迁移参见 [初始化说明](blackboard-edge.md#初始化防重状态) |
| 更名或迁移 | 同时更新本地 `origin`、Worker 的 `GH_REPOSITORY` 和令牌授权。先发布预演再切正式。更换 QQ 账号或集合时不要直接沿用旧状态 |
| 更新程序 | 模板不会自动更新。先审阅上游改动，在自己的私有仓库建分支移入需要的代码，保留本机配置、Worker 目标和私有数据分支。先跑测试、预演，再恢复自动任务 |
| 可选日历测试 | `DDL CalDAV synthetic probe` 会真实写入测试日程。仅在专用测试日历手动运行 `create` 再运行 `reschedule`，查看北京时间 2026-12-04 与 12-06 的 23:59。日期固定，可能需要回看历史。正常部署无需运行 |

可在本地使用有该仓库 Actions 读取权限的 GitHub CLI 登录会话运行 `python scripts/check-ddl-sync.py`，主调度为 Cloudflare 时加 `--cloudflare`。若无 GitHub CLI，使用 Actions 内置监控即可。定期查看 GitHub Actions 与 Cloudflare 的用量、失败通知及令牌到期日。

<a id="faq"></a>
## 8. 故障排查

| 现象 | 从哪里开始查 |
| --- | --- |
| `Missing settings` | 模板会在同步前检查必填项，仅报告缺失的配置名。按第 4 节区分 Secrets 和 Variables，补齐后再运行 |
| 工作流没有运行或显示 skipped | 确认在自己的 Private 仓库、默认分支 main、Actions 已启用，核对开关和手动输入。备用流程有意跳过时看 fallback 步骤 |
| `Could not load semester configuration` | 确认 Secret 是整份 TOML 正文，日期未加引号、课程代码唯一、文件无 BOM |
| `blackboard_failed` 或候选数异常 | 本机预览并核对学期、个人订阅、Gradebook 标识、云端访问限制和截止日。已过期作业不计入常规未来候选。登录重定向不能用校园密码绕过 |
| 初始化失败 | 检查是否已经初始化、订阅是否为空、QQ 集合和授权码、专用确认变量、状态分支写权限及分支规则。不要反复重建状态 |
| `pending_confirmation`、`confirmation_errors` 或重复项 | 暂停额外写入，先核对 QQ 原项、订阅和状态记录。回读 404 不能单独证明新建失败。不要手动删分支后重试 |
| Worker 配置错误、301、404 | 检查私有仓库完整名称、默认分支、GH_TOKEN 绑定、令牌覆盖范围、工作流文件是否在 main。改名后重新部署 |
| Worker 401、403、422 | 前两者检查令牌有效期、Actions 读写权限及组织审批。422 检查 main 中工作流输入定义和引用 |
| Worker 已接受请求但手机未更新 | 依次查对应 Actions 的实际模式、写入计数、回读、QQ 服务端与手机所选日历。确认修改的是同一个日程 |

求助时只提供脱敏后的错误类型、运行模式和计数。不要贴订阅链接、日历地址、邮件原文、令牌、真实课表、完整日志或状态文件。
