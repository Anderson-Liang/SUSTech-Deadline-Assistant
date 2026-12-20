# SUSTech Deadline Assistant

[![Offline tests](https://github.com/Anderson-Liang/SUSTech-Deadline-Assistant/actions/workflows/ci.yml/badge.svg)](https://github.com/Anderson-Liang/SUSTech-Deadline-Assistant/actions/workflows/ci.yml) · [MIT License](LICENSE)

> [!IMPORTANT]
> **首次部署请点这里 → [完整部署流程（docs/deployment.md）](docs/deployment.md)**
>
> 在仓库文件列表中打开 **docs → deployment.md**，即可查看 GitHub、Blackboard、QQ 邮箱、手机日历和 Cloudflare 的逐步操作说明。

**电脑关机后，新作业也能自动同步到手机日历。** 首次配置后，GitHub Actions 会定时读取南科大 Blackboard 的作业截止时间，写入 QQ 日历并回读核对。

- **无需自备服务器**　定时任务在你的私有 GitHub 仓库中运行，平时可以关闭浏览器，也不用在电脑上运行桌面客户端。
- **直接用手机自带的日历**　通过 CalDAV 接入 QQ 日历后，就能在支持该协议的系统日历里查看作业，无需另装专用 App。
- **无需向助手提供校园密码**　基础同步只需用 Blackboard 个人 ICS 订阅链接读取作业，不依赖浏览器登录状态。
- **延期后更新原日程**　启用改期同步后，助手按作业 ID 匹配已有日程。老师修改截止时间时，助手会更新原日程，遇到冲突则保留原记录供核对。

项目由社区独立维护，与学校官方系统无隶属关系。

**[从模板创建自己的私有仓库](https://github.com/Anderson-Liang/SUSTech-Deadline-Assistant/generate)** · [常见问题](docs/deployment.md#faq)

> 请选择 **Private**。个人 ICS 订阅、日历授权码和学期表只放在自己的私有环境中。公开 Fork 无法运行个人同步。不要向公开仓库提交真实课表、日历文件、运行日志或同步状态。

## 工作方式

```text
Blackboard 个人 ICS ───┐
                       ├── 私有 GitHub Actions ──→ QQ 日历 ──→ 手机 CalDAV
课程通知 IMAP（可选）──┘           ↑
                           GitHub 定时运行
                         或 Cloudflare Cron
```

- **作业与改期**　按 Gradebook 作业标识核对日程。启用改期后，已过原截止的作业延期到今天或以后也可更新。冲突时保留原日程供复核，不自动删除日程。
- **课程名补全**　可选用 [Windows Edge 扩展](docs/blackboard-edge.md) 在打开已登录的日程表时采集课程映射。没有映射时可先使用作业原名。
- **考试通知**　可选接入受控 IMAP 文件夹，解析符合规则的课程邮件。请人工核对原通知，重要截止时间以学校发布为准。
- **调度与监控**　GitHub 可独立运行。可选 [Cloudflare 主调度](docs/deployment.md#worker)，保留 GitHub 备用排程。监控检查同步摘要，手机显示仍需自行确认。

## 先用两条模拟数据试一试

安装 Python 3.11 或更高版本，在项目根目录运行，无需账号和第三方 Python 包。

```powershell
python -m ddl_assistant --demo
```

预期看到 `"mode": "dry-run"`、`"create": 2` 和 `"errors": 0`。两条候选分别为模拟作业和考试，不会写入真实日历。

## 部署顺序

**按页面查找**　[QQ 邮箱授权码](docs/deployment.md#qq) · [华为日历](docs/deployment.md#huawei) · [iPhone 日历](docs/deployment.md#iphone) · [其他 Android](docs/deployment.md#android) · [GitHub 设置](docs/deployment.md#settings) · [Cloudflare 网页配置](docs/deployment.md#dashboard)

1. [创建私有仓库](docs/deployment.md#repo)，准备学期表、Blackboard 订阅和专用 QQ 日历。
2. [填写 Secrets 和 Variables](docs/deployment.md#settings)，先保持自动写入关闭。
3. [初始化、预演、手动正式同步](docs/deployment.md#first)，确认 QQ 与手机显示后再开启定时任务。
4. 如需第二种调度方式，再[接入 Cloudflare](docs/deployment.md#worker)。换学期、暂停和回退见[日常运维](docs/deployment.md#ops)。

## 开发与验证

```powershell
python -m unittest discover
node --test cloudflare/worker.test.mjs edge-extension/test/collector.test.cjs
```

Node 测试建议使用 Node.js 24。测试使用合成样本和模拟服务。提交问题时请只附去除个人信息的复现步骤、错误类别和计数。
