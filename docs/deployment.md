# SUSTech Deadline Assistant 部署指南

从南科大 Blackboard 的个人日历订阅读取作业，按北京时间筛选，在 QQ 日历建立日程。手机通过 CalDAV 查看结果。只用 GitHub 就能关机同步。若希望由 Cloudflare 主动发起任务，再完成第 6 节。

## 第一次部署，从这里开始

按顺序完成下面五项。已经有私有部署的用户，直接跳到要调整的环节。网页的语言和版本可能不同，下文同时列出常见中英文按钮。示例用 `YOUR_LOGIN/my-ddl` 表示你的私有仓库。

- [ ] **电脑**　[准备环境](#prepare) → [在 GitHub 建立私有副本](#repo) → [填写学期表](#sources) → [取得 Blackboard 订阅](#bb)。
- [ ] **QQ 邮箱**　[开启 CalDAV、生成授权码](#qq) → [找到日历集合地址](#discover)。
- [ ] **手机**　按机型选择 [华为](#huawei) · [iPhone](#iphone) · [其他 Android](#android)。
- [ ] **GitHub**　[逐项添加密钥和开关](#settings) → [初始化、预演、正式同步](#first) → [开启定时与核对手机](#verify)。只用 GitHub 到这里就完成了。
- [ ] **可选 Cloudflare**　[创建 GitHub 令牌](#worker) → [网页点选部署](#dashboard) 或 [命令行部署](#cli) → [转正式模式](#switch)。

遇到问题时看 [日常运维](#ops) 和 [故障排查](#faq)。**第一次配置不要先开自动写入。** 先用一条你知道截止时间的作业对照测试。

> **隐私边界**　只在你自己的私有仓库中配置真实账号。能读取该仓库的人可能看见课程映射、状态分支和运行记录。能够修改工作流的人可能让新代码读取凭据。请控制协作者权限，审查每次工作流改动，遵守学校和日历服务的使用规定。若不允许云端处理课程数据，请停在离线演示。

<a name="prepare"></a>

## 1. 准备环境

| 用途 | 需要准备 |
| --- | --- |
| GitHub 定时同步 | GitHub 账号、可使用 Actions 的私有仓库、Blackboard 个人 ICS 订阅、专用 QQ 邮箱及 CalDAV 授权码 |
| 本机发现日历、核对截止时间 | Git、Python 3.11 或更新版本，Python 代码只用标准库 |
| 可选的 Cloudflare 主调度 | Cloudflare Workers 账号、仅授权一个仓库的 GitHub 细粒度令牌。仅命令行路线需 Node.js 24 与 npm |
| 可选的课程名补全 | Windows、Edge、Git Credential Manager 和当前用户的 Python 环境 |

### Windows 上怎样打开命令行

1. 在电脑上安装 [Python](https://www.python.org/downloads/windows/) 和 [Git for Windows](https://git-scm.com/download/win)。若 Python 安装器提供 **Add python.exe to PATH**，请勾选。只使用 Cloudflare 网页版时，无需安装 Node.js。
2. 打开文件资源管理器，进入你想存放项目的目录。单击窗口顶部的地址栏，输入 `powershell`，按回车。之后每次运行命令，都要在对应的项目目录中打开终端。
3. 分别输入 `python --version` 和 `git --version`，每行按一次回车。前者应为 3.11 或以上，后者应显示 Git 版本。刚安装后找不到命令时关闭终端再打开。若只有 `py` 可用，先试 `py -3 --version`，下文的 `python` 可换成 `py -3`。可选的 Edge 连接器仍需在 PATH 中能找到 `python`。
4. 在资源管理器中打开 **查看 → 显示 → 文件扩展名**，防止把配置存成 `.toml.txt` 或 `.env.blackboard.txt`。

不要在共享终端、直播或公开 CI 日志里操作真实凭据。

<a name="repo"></a>

## 2. 从模板创建私有仓库

### 2.1 在 GitHub 网页创建副本

1. 登录 [GitHub](https://github.com/)，打开[公开模板](https://github.com/Anderson-Liang/SUSTech-Deadline-Assistant)。在文件列表上方点 **Use this template → Create a new repository**。也可以[直接进入创建页面](https://github.com/Anderson-Liang/SUSTech-Deadline-Assistant/generate)。
2. **Owner** 选择自己的账号。**Repository name** 填 `my-ddl` 或其他未占用的名字。**Include all branches** 保持不勾选。
3. 可见性选择带锁的 **Private**。检查一次再点 **Create repository**。不要使用 Fork。
4. 创建完成后看左上角。应为 **你的账号 / my-ddl**，旁边有 **Private**，分支下拉框为 `main`。如果还显示模板作者或 **Public**，不要填入任何凭据。
5. 打开新仓库顶部 **Actions**。若出现启用提示，审阅工作流后点 **I understand my workflows, go ahead and enable them** 或相应的启用按钮。左侧应能看到 **DDL Assistant** 与 **DDL Sync Monitor**。
6. 只有 Actions 被禁用时才需要检查 **仓库 Settings → 左栏 Actions → General → Actions permissions**。允许使用 GitHub 官方的 `actions/checkout` 并保存。组织策略需允许同步任务声明 `contents: write` 和 `actions: read`。无需把默认令牌改成全局可写。

### 2.2 把自己的仓库下载到电脑

1. 回到新仓库的 **Code** 页，点绿色 **Code → Local → HTTPS**，点网址右侧的复制图标。
2. 回到 PowerShell，输入 `git clone `，在空格后粘贴刚复制的网址，按回车。首次弹出 GitHub 登录时，在浏览器中确认是自己的账号，按提示授权 Git Credential Manager。无需把密码写进网址。
3. 输入 `Set-Location my-ddl` 进入项目。如果用了别的仓库名，改成实际文件夹名。后续所有命令均从这里运行。下方为完整示例，已克隆过就从第 3 行开始。

```powershell
git clone https://github.com/YOUR_LOGIN/my-ddl.git
Set-Location my-ddl
git remote get-url origin
python --version
python -m unittest discover
python -m ddl_assistant --demo
```

演示用合成作业和考试，应看到 `mode=dry-run`、`create=2`、`errors=0`、`blackboard_qq_writes=0`。它不会验证真实账号。若测试失败，先解决环境或代码问题。

<a name="sources"></a>

## 3. 准备学期、订阅和专用 QQ 日历

### 3.1 学期配置

```powershell
Copy-Item config/semester.example.toml config/semester.local.toml -ErrorAction Stop
notepad config/semester.local.toml
```

第一条只在首次配置时运行，已有文件直接执行第二条。记事本打开后，把示例改成自己当前学期的起止日期、课程代码和课程名称。选择 **文件 → 保存**，编码用 UTF-8 无 BOM。若要添加课程，复制完整的 `[[courses]]` 段落放到文件末尾，再改各字段。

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

<a name="bb"></a>

### 3.2 在 Blackboard 复制个人日程表链接

1. 电脑浏览器打开[南科大 Blackboard](https://bb.sustech.edu.cn/)，完成学校登录。进入全局的 **日程表 / Calendar**，确认能看到多门课的作业。根据页面选择其中一条路径。
   - **左侧有日历列表**　展开日程表侧栏，滚动到底部，找 **获取外部日历链接 / Get External Calendar Link** 或 iCal 导出按钮。点击后复制弹窗中的完整订阅地址。
   - **有日历设置齿轮**　点右上角齿轮 → 设置面板的 **…** → **Share Calendar / 共享日历** → 复制共享链接。参见 [Blackboard 日历帮助](https://help.anthology.com/blackboard/student/en/original-course-view/stay-in-the-loop/calendar.html)。

   不要复制浏览器地址栏的日程表页面。若只下载了文件，返回原按钮查找复制链接的选项。若学校未开放订阅，请先向管理员确认。

2. 若以 `webcal://` 开头，仅把前缀换为 `https://`。核实主机为 `bb.sustech.edu.cn`。打开记事本，点 **文件 → 另存为**，选刚克隆的项目根目录（与 `README.md` 同层）。把「保存类型」改为 **所有文件**，文件名填 `.env.blackboard`，编码选 UTF-8，点 **保存**。在文件里只放这一行完整链接并按 Ctrl+S 保存，不加引号、变量名或空格。链接相当于私密凭据，不要粘贴到 Issue、命令行或截图中。
3. 在本机核对真实作业，以下预览会在本机显示标题和时间。

```powershell
git check-ignore .env.blackboard config/semester.local.toml
python -m ddl_assistant --preview-blackboard
```

第一条应列出两个路径。后者会读本机学期配置和订阅。对照两三门课的原始通知，确认时间是提交截止而非开放时间，尤其注意跨日和 23:59。缺失课程名时可以先按作业原名同步。若没有任何可识别的 Gradebook 作业，请先检查学期和订阅，等有样本再初始化。不要上传校园密码或 Cookie。

<a name="qq"></a>

### 3.3 QQ 邮箱网页版，开启日历服务并取得授权码

**在电脑浏览器打开 [mail.qq.com](https://mail.qq.com/)**。使用专门用于本项目的 QQ 邮箱，优先选一个没有私人日程的账号。扫码登录后，先核对页面显示的完整邮箱地址。后续手机和 GitHub 都要使用同一个账号。

1. 打开服务管理页面，按你看到的界面选一条路径。
   - **新版**　右上角齿轮 **设置 → 账号与安全 → 安全设置**。向下找到第三方客户端服务区域。若看到 **管理服务**，点进去。
   - **经典版**　顶部 **设置 → 帐户（或账户）**，向下滚动到 **POP3/IMAP/SMTP/Exchange/CardDAV/CalDAV 服务** 区域。
   - **手机浏览器只有简版**　若侧栏有 **设置 → 切换至标准版**，切换后再找上述入口。没有时改用电脑网页。
2. 确认这一组服务包含 **CalDAV**。若页面按服务分行，找到 **CardDAV/CalDAV** 所在行。只开启收取邮件的 IMAP 无法完成日历配置。
3. 如果显示 **未开启**，点 **开启服务**，按 QQ 弹窗完成安全验证。验证通过后若直接显示授权码，跳到第 5 步。
4. 如果显示 **已开启**，点 **管理服务 → 生成授权码**。部分界面直接显示 **生成授权码**，按页面提示完成验证。无需先关闭正在使用的服务。
5. 点 **复制**，保存到个人密码管理器。不要使用 QQ 登录密码，也不要将短信验证码填入项目。如果允许生成多份授权码，可以给 GitHub 和手机分开保存，便于单独撤销。
6. 保留这个页面，继续下一节。若错过授权码显示窗口，可回到管理服务重新生成。不要把生成结果发给其他人。

页面参考：[QQ 邮箱新版入口](https://help.aliyun.com/zh/model-studio/connector/qq-mail) · [华为的 QQ 授权码图示](https://consumer.huawei.com/cn/support/content/zh-cn16108643/) · [QQ 日历服务器和 CalDAV 入口](https://help.dida365.com/articles/7190959806838996992)。

<a name="discover"></a>

### 3.4 找到 GitHub 需要的日历集合地址

回到项目目录的 PowerShell，运行以下命令。这个脚本只读取日历列表。

```powershell
python discover_qq.py
```

1. 看到 `Dedicated QQ email address:`，输入完整 QQ 邮箱地址，再按回车。
2. 看到 `QQ CalDAV app password:`，粘贴第 3.3 节生成的授权码，按回车。输入时看不到字符和星号属于正常现象，不要反复粘贴。
3. 成功时屏幕会列出一个或多个日历。下面是虚构的输出示意，**不要复制其中的示例地址**。

```json
[
  {
    "calendar": "示例日历",
    "url": "https://dav.qq.com/calendar/EXAMPLE_ONLY/"
  }
]
```

4. 对照 `calendar` 确认专用日历名称，复制同一组中 `url` 的完整内容，保留路径和末尾斜杠，不含双引号。稍后填入 `CALDAV_COLLECTION_URL`。如果有多个同名日历或无法确定用途，停在这里，先核实账号和集合。
5. 遇到 401 或 403，先核对完整邮箱、CalDAV 服务和客户端授权码。若结果没有日历，检查服务是否可用。不要把猜测的地址填到 GitHub。

| 用在哪里 | 该填什么 |
| --- | --- |
| 手机的服务器地址 | `dav.qq.com`，要求完整网址时填 `https://dav.qq.com` |
| GitHub 的 `CALDAV_COLLECTION_URL` | 上一步返回的实际完整集合地址，包含 `/calendar/…` |
| GitHub 的 `BLACKBOARD_ICS_URL` | 第 3.2 节从 Blackboard 取得的私密链接，与 QQ 无关 |

### 3.5 手机日历接入，按机型选一条

此时手机日历是空的也正常。先确认账号能保存，完成第 5 节正式写入后再查作业。使用 CalDAV 账户即可，无需同时订阅 Blackboard 原始 ICS，否则可能看到两份日程。

<a name="huawei"></a>

#### 华为手机或平板

1. 打开系统自带的 **日历** App，点左上角 **☰** 展开侧栏。
2. 点 **添加 → 导入日程 → 添加 CalDAV 日历**。若有多个导入方式，选 CalDAV，避免选择一次性导入本地文件。
3. **服务器地址** 填 `https://dav.qq.com`。若界面已经固定显示 `https://`，只补 `dav.qq.com`。
4. **用户名 / 账号** 填完整 QQ 邮箱，**密码** 填 QQ 客户端授权码。若有 **描述**，可以填「南科大 DDL」。
5. 点页面上的 **登录 / 下一步**，通过验证后按提示完成添加。有日历列表时选第 3.4 节确认的日历。
6. 回到日历首页，重新打开左上角 **☰**。在新账户下勾选对应日历，确保处于显示状态。若有刷新或同步按钮，点一次。不要为了刷新反复添加同一个账号。

[华为官方的 CalDAV 添加路径和 HTTPS 说明](https://consumer.huawei.com/cn/support/content/zh-cn16080632/)。不同系统版本提供的入口可能不同。若没有 CalDAV 菜单，不要改用不加密的 HTTP。如果设备支持安装 Android 应用，可考虑下方 Android 方案。

<a name="iphone"></a>

#### iPhone

1. 打开系统 **设置 → App → 日历 → 日历账户 → 添加账户**。旧系统若没有「App」这一层，直接在设置内搜索「日历账户」。
2. 点 **添加其他账户 / 其他 → CalDAV 账户 / 添加 CalDAV 账户**。不要选「添加已订阅的日历」。
3. **服务器** 填 `dav.qq.com`，**用户名** 填完整 QQ 邮箱，**密码** 填客户端授权码，**描述** 填「南科大 DDL」。
4. 点右上角 **下一步**。验证通过后保持 **日历** 开关开启，点 **存储 / 保存**。如果提示无法使用 SSL，请检查地址与凭据，不要同意关闭 SSL。
5. 打开系统 **日历** App，点底部 **日历**，在刚添加的账户下勾选对应日历，点 **完成**。需要刷新时，在日历列表中向下拉。
6. 若更新慢，回到 **设置 → App → 日历 → 日历账户 → 抓取新数据**，查看该账号抓取方式和间隔。服务端写入完成后手机仍可能等待下一次抓取。

[Apple 官方 CalDAV 账户与抓取设置](https://support.apple.com/zh-cn/guide/iphone/iphc37be2016/ios)。

<a name="android"></a>

#### 其他 Android 手机

1. 在系统设置中搜索 **CalDAV**。若系统提供对应账户，填入 `https://dav.qq.com`、完整 QQ 邮箱和授权码，启用日历同步。找不到原生入口时，可使用支持 Android 日历存储的 [DAVx⁵](https://www.davx5.com/)。
2. 使用 DAVx⁵ 时，打开应用，按引导允许日历读写。点 **＋** 添加账户，选择使用 **URL 和用户名** 登录。
3. **基础 URL** 填 `https://dav.qq.com`，输入 QQ 邮箱和授权码，点登录。按提示确认账号名称并创建账户。
4. 打开新账户的 **CalDAV** 页，勾选对应日历，点同步按钮。只同步日历时不必勾选通讯录。
5. 打开手机日历 App，在侧栏或设置的「管理日历 / 要显示的日历」中打开新账户下的日历。若一直不更新，检查日历权限、系统自动同步和后台电量限制。

[DAVx⁵ 设置指南](https://manual.davx5.com/introduction.html)。厂商日历若不显示 Android 系统日历存储中的账户，需要改用支持该存储的日历应用。

<a name="settings"></a>

## 4. 在 GitHub 填写配置

### 4.1 添加五个 Secrets

1. 打开自己的 **Private** 仓库。看仓库名下方的一排标签，点 **Settings**。窗口较窄时先展开末尾的 **…**。这里用的是仓库设置，别点右上角头像里的个人设置。
2. 在设置左栏向下滚动，展开 **Secrets and variables**，点它下方的 **Actions**。如果看到了工作流运行记录，说明进了顶部 Actions 标签，请回到 Settings。
3. 选 **Secrets** 标签，在 **Repository secrets** 区域点 **New repository secret**。不需要创建 Environment。
4. 先试第一项。**Name** 填 `DDL_SEMESTER_TOML`。用记事本打开 `config/semester.local.toml`，按 Ctrl+A、Ctrl+C，回到网页的 **Secret** 大文本框，按 Ctrl+V。保留换行，不要复制 Markdown 代码围栏或文件路径。
5. 点 **Add secret**。回到列表后看到这个名字即为保存成功。GitHub 不会再次显示原值，填错时点该行铅笔图标，重新粘贴完整值，再点 **Update secret**。
6. 按同一路径再添加下面四项。每次只添加一项，名称中不要带等号。地址、邮箱和授权码只粘贴值，不要再包一层引号。

| Repository secret | 填什么 |
| --- | --- |
| `DDL_SEMESTER_TOML` | 上述本机 TOML 文件全部正文，保留换行，不填文件名 |
| `BLACKBOARD_ICS_URL` | 第 3.2 节核对过的完整 HTTPS 链接 |
| `CALDAV_COLLECTION_URL` | 发现命令返回的专用日历集合 URL |
| `CALDAV_USERNAME` | 专用 QQ 邮箱完整地址 |
| `CALDAV_APP_PASSWORD` | QQ 客户端授权码，勿用账号登录密码 |

### 4.2 添加五个 Variables

1. 留在 **Settings → Secrets and variables → Actions**，切换到旁边的 **Variables** 标签。
2. 在 **Repository variables** 下点 **New repository variable**。例如 **Name** 填 `DDL_ENABLE_SCHEDULE`，**Value** 只填数字 `0`，点 **Add variable**。
3. 按下表逐个添加其余开关。`1` 表示开启，`0` 表示关闭。前两项涉及人工核对，尚未确认时先填 `0`，完成核对再改为 `1`。
4. 修改已有值时，在列表中找到同名行，点右侧铅笔图标，改 **Value**，点 **Update variable**。回到列表核对值已改变。以后本文提到「把开关改成 1」都按此路径操作。

| Repository variable | 初始设置 | 何时开启 |
| --- | --- | --- |

| `DDL_DEDICATED_CALENDAR_CONFIRMED` | 确认专用集合后填 `1` | 云端只读检查日历也需要 |
| `DDL_BLACKBOARD_VERIFIED` | 核对过截止时间后填 `1` | 首次正式写入前必须确认 |
| `DDL_ENABLE_RESCHEDULES` | `0` | 想让同一作业改期时设 `1`，重新预演后再正式运行 |
| `DDL_ENABLE_SCHEDULE` | `0` | 手动正式验收后改为 `1`，启用自动写入 |
| `DDL_CLOUDFLARE` | `0` | 只有 Worker 预演通过后才改为 `1` |

**配置检查**　初次只用 Blackboard 时，Secrets 列表应有上面五个名字。Variables 列表中，真实数据已核对后前两项为 `1`，后三项先为 `0`。无需创建 `GITHUB_TOKEN` 或 `DDL_SYNC_STATE_TOKEN`。不要把任何授权码、日历地址或令牌放进 Variables。

[GitHub 密钥操作说明](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-secrets) · [GitHub 变量操作说明](https://docs.github.com/en/actions/how-tos/write-workflows/choose-what-workflows-do/use-variables)

**可选邮件来源**　建议先完成 Blackboard 验收。若获准使用 IMAP SSL，设置 Variables 中的 `DDL_IMAP_HOST` 和 `DDL_IMAP_FOLDER`，Secrets 中的 `DDL_IMAP_USERNAME` 和 `DDL_IMAP_SECRET`，并在每门课填写 `allowed_sender_addresses` 后更新 TOML Secret。四项一起设置，停用时全部移除。程序只读最近约 21 天的专用文件夹，仅核对 From 字段不能证明发件人身份。只接入经服务器规则核验的通知。先在关闭自动写入的状态下预演。监控以 Blackboard 为准，纯邮件部署不适用。

<a name="first"></a>

## 5. 初始化、预演、正式同步

### 5.1 找到运行按钮，先认识四个复选框

1. 回到私有仓库顶部，点 **Actions**，左栏点 **DDL Assistant**。不要选 **DDL CalDAV synthetic probe**，它会真实写入一条固定日期的测试日程。
2. 在运行记录列表右上方点 **Run workflow ▼**。**Use workflow from** 选 `Branch: main`。第一个按钮只打开面板，面板底部的绿色按钮才真正提交任务。
3. 界面可能显示英文说明，按下表辨认。**每次只按当前步骤勾选，其他全部清空。**

| 面板中的英文说明开头 | 对应输入 | 第一次初始化 | 第二次预演 | 第三次正式写入 |
| --- | --- | :---: | :---: | :---: |
| Reserved for Cloudflare Cron | `cloudflare` | 不勾 | 不勾 | 不勾 |
| Sync verified Blackboard assignments in QQ | `apply` | 不勾 | 不勾 | **勾选** |
| Do not create new Blackboard appointments in QQ | `existing_only` | 不勾 | 不勾 | 不勾 |
| Record the existing QQ appointments | `initialize_sync_state` | **勾选** | 不勾 | 不勾 |

### 5.2 每次运行后到哪里看结果

1. 先按上表中「第一次初始化」那一列选择，点面板底部绿色 **Run workflow**。若已经初始化过，直接从「第二次预演」开始。
2. 等列表出现新记录，必要时刷新。点最上方与刚才时间相符的 **DDL manual**，再点左侧 **Jobs → sync**。
3. 展开 **Apply only after acceptance** 左边的小三角，滚到这个步骤末尾，找一行以 `{` 开头的 JSON。对照下表确认本次结果。若出现红叉，先展开第一个失败步骤，查[排错表](#faq)。
4. 只有本次通过后才回到左侧 **DDL Assistant**，再次点 **Run workflow**，按下一列重新勾选。**不要用 Re-run jobs 切换预演和正式模式**，它会沿用原来的输入。参见 [GitHub 手动运行说明](https://docs.github.com/en/actions/how-tos/manage-workflow-runs/manually-run-a-workflow)。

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

<a name="verify"></a>

### 5.3 在手机核对一条作业，再开启自动运行

1. 选一条在第 3.2 节预览中出现的未来作业，记下标题和北京时间。例如预览显示 4 月 20 日 23:59，就在手机日历中打开 **4 月 20 日**，点当天列表中对应的标题。
2. 在日程详情里核对 **开始时间**、所属日历和标题。找不到时先确认手机已勾选刚接入的 QQ 日历，并刷新或等下一次同步。看到两条时分别点开检查来源，排除同时订阅原始 ICS 的情况。
3. 确认显示正确后，按第 4.2 节进入仓库 **Settings → Secrets and variables → Actions → Variables**，找到 `DDL_ENABLE_SCHEDULE`，点铅笔，把 `0` 改为 `1`，点 **Update variable**。若希望自动改期，先把 `DDL_ENABLE_RESCHEDULES` 设为 `1` 并重新预演，核对拟更新数量再开启排程。
4. 到最近一次计划运行时间（每小时的第 17 分钟），打开 **Actions → DDL Assistant → DDL scheduled → sync → Apply only after acceptance**。例如 14:05 开启，可从 14:17 开始查看。确认 `mode=apply`。GitHub 排程可能延迟。
5. 首次定时运行结束后，点 **Actions → DDL Sync Monitor → Run workflow → main → Run workflow**，打开最新一条记录，点 **monitor → Check the latest scheduled sync**，找 `"status": "verified"`。这个监控检查的是自动运行，单独手动执行过 `apply` 时可能尚无可验证记录。

**只用 GitHub 的同学到这里即可。** 保持 `DDL_CLOUDFLARE=0`，日后换学期或暂停见[第 7 节](#ops)。

<a name="worker"></a>

## 6. 可选的 Cloudflare 主调度

Worker 只通过 GitHub API 查询目标仓库及运行记录、发起 `ddl-sync.yml`。它没有公开 HTTP 入口，不需要域名，也不存放 Blackboard 或 QQ 凭据。实际读取和写入仍由 GitHub Actions 完成，仍消耗 Actions 用量。先完成第 5 节，保留 `DDL_ENABLE_SCHEDULE=1` 和 `DDL_CLOUDFLARE=0`。此时 GitHub 原生排程仍会正式同步。

### 6.1 创建最小权限的 GitHub 令牌

1. 在 GitHub 点右上角头像 → **Settings**。这次进入的是个人设置。滚到左栏下方，点 **Developer settings → Personal access tokens → Fine-grained tokens → Generate new token**。也可[直接打开令牌创建页](https://github.com/settings/personal-access-tokens/new)。按提示完成身份验证。
2. **Token name** 填 `ddl-cloudflare-scheduler`。**Expiration** 选一个你能按时更换的期限，记下到期日。**Resource owner** 选持有私有仓库的账号。
3. 在 **Repository access** 选 **Only select repositories**。点 **Select repositories**，搜索自己的 `my-ddl`，勾选后确认下方只有目标私有仓库。若搜不到，检查 Resource owner。不要选公开模板或 All repositories。
4. 在 **Permissions** 中点 **Add permissions**，搜索并添加仓库权限 **Actions**。在 Actions 行的 **Access** 下拉框中选 **Read and write**。保留自动添加的 **Metadata → Read-only**。此令牌不需要 Contents 写权限。
5. 滚到底部，点 **Generate token**，在确认框复核仓库和权限再确认。若组织要求审批，先等批准。点生成结果旁的复制图标，暂存到密码管理器。离开后通常无法再次查看原值。

这个令牌能触发该私有仓库中的工作流。只把它填在 Cloudflare 的 **Secret** 或 Wrangler 的隐藏输入提示中，不写入源码、普通文本变量、仓库或聊天。参见 [GitHub 令牌设置](https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/managing-your-personal-access-tokens) 和 [工作流 API](https://docs.github.com/en/rest/actions/workflows)。

**接下来二选一。** 没用过 Wrangler，建议走 A。已经用配置文件管理 Worker 的用户走 B。不要用两种方式重复创建 Worker 或添加两份定时器。

<a name="dashboard"></a>

### 6.2 A 路线　在 Cloudflare 网页上完成部署

#### A1. 创建空白 Worker

1. 打开 [Cloudflare 控制台](https://dash.cloudflare.com/)，点 **Log in** 登录。首次使用可点 **Sign up** 注册并完成邮箱验证。选择自己的账户，进入账户首页。无需添加网站或购买域名。
2. 在左侧找到 **Workers & Pages**。若导航按产品分组，展开 **Compute & AI** 或用控制台搜索框搜索 `Workers & Pages`。不要进入某个域名的 DNS 页面。
3. 点 **Create application**，选择 **Start with Hello World! / Hello World**。若先询问应用类型，选 **Worker**。这里不需要连接 GitHub 仓库。首次使用若要求设置 workers.dev 子域名，按页面提示完成。
4. 在 **Worker name** 填一个当前账号中未被占用的名称，如 `my-ddl-scheduler`。确认没有覆盖其他应用，点 **Deploy → Continue to project** 或返回列表点刚创建的名称。此时只部署了示例代码，先不要填写密钥。
5. 在这个 Worker 的 **Settings → Domains & Routes**，找到 `workers.dev` 行，点右侧 **… → Disable** 并确认。若有 **Preview URLs** 行，也把它设为 **Disabled**。不要添加自定义域名或路由。定时同步不依赖公开网址。

#### A2. 把项目代码放进 Worker

1. 打开另一个浏览器标签页，进入自己的 GitHub 私有仓库，依次点 **Code → main 分支 → cloudflare → worker.mjs**。在文件右上角点 **Copy raw file**，或点 **Raw** 后全选并复制纯文本。不要复制测试文件、网页行号或 `wrangler.toml`。
2. 回到对应 Worker 页面，点右上角 **Edit code**。在左侧选中当前入口脚本，点入代码区，按 Ctrl+A 清除原示例，再 Ctrl+V 粘贴。保留原来的入口文件名即可。
3. 核对代码中有 `export default` 和 `async scheduled`，没有 Hello World 示例内容。点右上角 **Deploy**，若弹出确认框再次点 **Deploy**。等待发布成功后返回 Worker 详情页。这个脚本只处理定时事件，浏览器预览窗口没有网页属于预期现象。

[Cloudflare 网页编辑器示例](https://developers.cloudflare.com/workers/versions-and-deployments/gradual-deployments/) · [关闭 workers.dev](https://developers.cloudflare.com/workers/configuration/routing/workers-dev/) · [关闭预览 URL](https://developers.cloudflare.com/workers/configuration/previews/)。

#### A3. 添加两个文本变量和一个加密密钥

1. 在该 Worker 的 **Settings** 中找 **Variables and Secrets**，点 **Add**。在弹出的表单依次选择 **Type**、填写 **Variable name** 和 **Value**。
2. 按下表添加三项。每项点 **Deploy** 保存。若面板允许一次多项，点 **Add variable** 继续，最后一并点 **Deploy**。不要在值两侧带引号。

| Type | Variable name | Value |
| --- | --- | --- |
| Text | `GH_REPOSITORY` | 私有仓库地址中 `github.com/` 后面的两段，例如 `YOUR_LOGIN/my-ddl`。替换为本人实际值，不带 `.git` |
| Text | `SYNC_MODE` | 小写 `preview` |
| **Secret** | `GH_TOKEN` | 第 6.1 节复制的 GitHub 细粒度令牌 |

3. 返回列表，确认两个文本值正确，`GH_TOKEN` 显示为加密密钥且看不到明文。若曾误填为 Text，请撤销旧令牌并生成新令牌，用 Secret 类型重新保存。
4. 若需在控制台查看历史日志，打开 **Settings → Observability**，查看 **Workers Logs**。若为关闭且提供开启选项，点 **Enable**，按提示保存或部署。日志中不要打印令牌或日历信息。

[Cloudflare 普通变量](https://developers.cloudflare.com/workers/configuration/environment-variables/) · [加密密钥](https://developers.cloudflare.com/workers/configuration/secrets/) · [运行日志](https://developers.cloudflare.com/workers/observability/logs/workers-logs/)。

#### A4. 添加每小时两次的 Cron

1. 进入 **Settings → Triggers → Cron Triggers**。若页面显示 **Trigger Events**，点旁边的 **Add** 并选择 **Cron Triggers**。
2. 点 **Add / Add Cron Trigger**，选择可输入表达式的 **Cron expression / Custom** 模式。只粘贴下面这一行，不加引号或方括号。

```text
7,17 * * * *
```

3. 确认每小时第 **07** 和 **17** 分钟执行，点 **Add / Save**，如有部署确认则确认。回到列表核对只有这一条表达式。它表示每小时两个固定时刻，不是每隔 7 分钟运行。
4. 新增或修改可能需要最长约 15 分钟传播。可到 **Settings → Trigger Events → View events** 查看触发记录，或到 **Observability** 查看日志。不要用浏览器访问 Worker URL 来测试定时任务。
5. **网页用户直接跳到[第 6.4 节](#cfcheck)**，无需再执行下方命令。参见 [Cloudflare Cron Triggers](https://developers.cloudflare.com/workers/configuration/cron-triggers/)。

<a name="cli"></a>

### 6.3 B 路线　用 Wrangler 命令行部署

仅选 B 路线时需要这一步。先安装 [Node.js](https://nodejs.org/) 24，回到项目根目录。逐行运行以下命令。登录时若浏览器弹出权限申请，先确认所选账户，再按提示授权。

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

#### 打包、部署预演、写入密钥

```powershell
npx wrangler@4.176.0 deploy --config cloudflare/wrangler.toml --dry-run
npx wrangler@4.176.0 deploy --config cloudflare/wrangler.toml
npx wrangler@4.176.0 secret put GH_TOKEN --config cloudflare/wrangler.toml
npx wrangler@4.176.0 secret list --config cloudflare/wrangler.toml
npx wrangler@4.176.0 deployments list --config cloudflare/wrangler.toml
```

第一条只打包，核对目标和模式再执行第二条。第三条按提示粘贴 GitHub 令牌。第四条只需确认绑定名 `GH_TOKEN`。从创建到写入密钥之间若恰好触发，Worker 会因配置不完整停止。参考 [Cloudflare Secrets](https://developers.cloudflare.com/workers/configuration/secrets/)。

在 Cloudflare → Workers & Pages → 对应 Worker → Settings 中检查 Cron Triggers 和变量。在 Observability 日志查看结果，或运行 `npx wrangler@4.176.0 tail --config cloudflare/wrangler.toml`，观察后按 Ctrl+C 退出。Cron 使用 UTC，新增或修改可能需要最长约 15 分钟传播，见 [Cloudflare Cron Triggers](https://developers.cloudflare.com/workers/configuration/cron-triggers/)。

<a name="cfcheck"></a>

### 6.4 两条路线都要检查预演

1. 等待下一个触发时刻。例如北京时间 14:02 完成配置，可先看 14:07，再看 14:17。若刚新增触发器，考虑配置传播延迟。
2. 在 Cloudflare 打开 **Workers & Pages → 自己的 Worker → Observability**，选对应时间段的日志。出现 `dispatch accepted` 表示 GitHub 接受请求。`already dispatched` 表示本时段已发过同模式任务。没开日志时可直接查看 GitHub。
3. 在 GitHub **私有仓库 → Actions → DDL Assistant**，找到 **DDL Cloudflare preview**。点进去，依次展开 **sync → Apply only after acceptance**。核对 `mode=dry-run`、`blackboard_source_read=1`、`errors=0`、`blackboard_qq_writes=0`。
4. 同一时段可能还有 **DDL scheduled**，那是 GitHub 原生排程。在预演阶段它仍会按第 5 节设置正式同步。找不到 **DDL Cloudflare preview** 时，不要切到正式模式，先检查目标仓库名、密钥和触发器。

<a name="switch"></a>

### 6.5 切换正式模式

1. **先改 GitHub**。在私有仓库点 **Settings → Secrets and variables → Actions → Variables**，找到 `DDL_CLOUDFLARE`，点铅笔，将值改为 `1`，点 **Update variable**。同时确认 `DDL_ENABLE_SCHEDULE` 仍为 `1`。
2. **再改 Cloudflare**。只选与前面一致的一种方式。
   - **网页 A**　打开 **Workers & Pages → 对应 Worker → Settings → Variables and Secrets → Edit**，找到 `SYNC_MODE`，把 `preview` 改成 `apply`，点 **Deploy**。回到变量列表核对两个 Text 值和一个 Secret。保留原 Cron，不需要创建新 Worker。
   - **命令行 B**　运行下面的命令。`--var` 只覆盖本次部署，以后发布正式版也要带上它，否则会回到文件中的预演模式。

```powershell
npx wrangler@4.176.0 deploy --config cloudflare/wrangler.toml --var SYNC_MODE:apply
```

3. **核对实际运行**。到下一次触发时间，点私有仓库 **Actions → DDL Assistant → DDL Cloudflare apply → sync → Apply only after acceptance**。确认分支为 `main`、`mode=apply`，按第 5 节核对计数和手机显示。没有变化时写入数为 0 很正常。
4. **验证监控**。等第 3 步完成后，按第 5.3 节运行 **DDL Sync Monitor**，检查 `status=verified`。如果在第一次正式调度之前检查，可能看到没有正式记录的提示。

#### 掌握调度时间

| 每小时计划时刻 | 执行方式 |
| --- | --- |
| 第 07 分钟 | Worker 检查本小时第 07 分钟起的同模式运行，缺少记录则发起调度 |
| 第 17 分钟 | Worker 再检查一次。已失败、已取消或跳过的同模式运行会报错，不盲目重发 |
| 第 17 分钟 | GitHub 原生排程独立触发。Cloudflare 模式下，最近一次正式调度在 90 分钟内成功则跳过业务步骤，否则执行备用同步 |
| 第 52 分钟 | 监控检查最近一次主调度和摘要，超过 100 分钟没有新记录会报错 |

时间均为目标分钟，GitHub 可能延迟。Worker 不处理距该小时第 07 分钟已达 30 分钟的迟到事件。并发触发或 GitHub 记录延迟可见时仍可能多次触发，保留同步并发组和状态分支。监控依赖 GitHub 排程，无法独立覆盖 GitHub 整体中断。Cloudflare 模式下备用成功不会掩盖主调度异常。

<a name="ops"></a>

## 7. 日常运维

### 临时停用和恢复时怎么点

1. 在 GitHub 私有仓库 **Settings → Secrets and variables → Actions → Variables**，把 `DDL_ENABLE_SCHEDULE` 改为 `0` 保存。回到 **Actions** 查看是否有黄色在途记录，已开始的任务可能仍会写入。
2. 如果使用 Cloudflare 网页路线，进入 **Workers & Pages → 对应 Worker → Settings → Triggers → Cron Triggers**，先记下 `7,17 * * * *`，再通过该条右侧菜单停用。如果只有删除入口，只移除该条 Cron，保留 Worker 和密钥。命令行路线请在 `wrangler.toml` 中改为 `crons = []` 后重新部署，不要两端同时维护。
3. 若只想恢复 GitHub 原生排程，把 `DDL_CLOUDFLARE` 改为 `0`，再把 `DDL_ENABLE_SCHEDULE` 改为 `1`。若要恢复 Cloudflare，按第 6 节原路线恢复触发器，先验收 preview 再切换 apply。不要再做一次初始化。

### 其他维护操作

| 需求 | 操作 |
| --- | --- |
| 只用 GitHub | 先把 `DDL_CLOUDFLARE` 改回 `0`，保留 `DDL_ENABLE_SCHEDULE=1`，随后停用 Worker 的 Cron。核对下一次 `DDL scheduled` 业务摘要 |
| 暂停所有自动写入 | `DDL_ENABLE_SCHEDULE=0`，停用 Cloudflare Cron，检查是否有在途或排队任务。若曾单独开启合成测试，也移除 `DDL_SCHEDULED_PHASE` 或停用测试工作流。手动 `apply` 仍能写入 |
| 更换令牌 | 创建同范围的新令牌。网页路线到 Worker 的 **Settings → Variables and Secrets → Edit**，更新 `GH_TOKEN` 并部署。命令行路线再运行第 6.3 节的 `secret put` 命令。核对下一次调度后撤销旧令牌。怀疑泄露时先撤销再补发 |
| 更换学期 | 先暂停，更新本机 TOML 和 GitHub Secret，刷新可选课程映射，重新预演。保留原日历及状态分支。旧版跨学期标识迁移参见 [初始化说明](blackboard-edge.md#初始化防重状态) |
| 更名或迁移 | 同时更新本地 `origin`、Worker 的 `GH_REPOSITORY` 和令牌授权。先发布预演再切正式。更换 QQ 账号或集合时不要直接沿用旧状态 |
| 更新程序 | 模板不会自动更新。先审阅上游改动，在自己的私有仓库建分支移入需要的代码，保留本机配置、Worker 目标和私有数据分支。先跑测试、预演，再恢复自动任务 |
| 可选日历测试 | `DDL CalDAV synthetic probe` 会真实写入测试日程。仅在专用测试日历手动运行 `create` 再运行 `reschedule`，查看北京时间 2026-12-04 与 12-06 的 23:59。日期固定，可能需要回看历史。正常部署无需运行 |

可在本地使用有该仓库 Actions 读取权限的 GitHub CLI 登录会话运行 `python scripts/check-ddl-sync.py`，主调度为 Cloudflare 时加 `--cloudflare`。若无 GitHub CLI，使用 Actions 内置监控即可。定期查看 GitHub Actions 与 Cloudflare 的用量、失败通知及令牌到期日。

<a name="faq"></a>

## 8. 故障排查

| 现象 | 从哪里开始查 |
| --- | --- |
| `Missing settings`（公开模板版） | 模板会在同步前检查必填项，仅报告缺失的配置名。按第 4 节区分 Secrets 和 Variables，补齐后再运行 |
| 工作流没有运行或显示 skipped | 确认在自己的 Private 仓库、默认分支 main、Actions 已启用，核对开关和手动输入。备用流程有意跳过时看 fallback 步骤 |
| `Could not load semester configuration` | 确认 Secret 是整份 TOML 正文，日期未加引号、课程代码唯一、文件无 BOM |
| `blackboard_failed` 或候选数异常 | 本机预览并核对学期、个人订阅、Gradebook 标识、云端访问限制和截止日。已过期作业不计入常规未来候选。登录重定向不能用校园密码绕过 |
| 初始化失败 | 检查是否已经初始化、订阅是否为空、QQ 集合和授权码、专用确认变量、状态分支写权限及分支规则。不要反复重建状态 |
| `pending_confirmation`、`confirmation_errors` 或重复项 | 暂停额外写入，先核对 QQ 原项、订阅和状态记录。回读 404 不能单独证明新建失败。不要手动删分支后重试 |
| Worker 配置错误、301、404 | 检查私有仓库完整名称、默认分支、GH_TOKEN 绑定、令牌覆盖范围、工作流文件是否在 main。改名后重新部署 |
| Worker 401、403、422 | 前两者检查令牌有效期、Actions 读写权限及组织审批。422 检查 main 中工作流输入定义和引用 |
| Worker 已接受请求但手机未更新 | 依次查对应 Actions 的实际模式、写入计数、回读、QQ 服务端与手机所选日历。确认修改的是同一个日程 |

求助时只提供脱敏后的错误类型、运行模式和计数。不要贴订阅链接、日历地址、邮件原文、令牌、真实课表、完整日志或状态文件。
