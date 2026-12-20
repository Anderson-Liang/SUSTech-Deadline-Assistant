# 在 Edge 自动补 Blackboard 作业科目

扩展安装并保持启用后，打开已登录的南科大 Blackboard「日程表」就会触发。Edge 恢复这个标签页也能触发。只打开 Edge 或停在 Blackboard 首页时，等进入日程表才开始采集。

## 本机安装

1. 在日常使用的 Edge 配置文件打开 `edge://extensions`，开启「开发人员模式」，选择「加载解压缩的扩展」，选中本项目的 `edge-extension` 文件夹。从扩展卡片复制 ID。
2. 在项目目录的 PowerShell 注册当前 Windows 用户的连接器。Python 3.11 或更新版本需能用 `python` 启动。

   ```powershell
   .\scripts\install-blackboard-edge.ps1 -ExtensionId '<替换成扩展 ID>'
   ```

3. 确认 `config/semester.local.toml` 已配置当前学期及课程名称和别名，`.env.blackboard` 含现有私有订阅链接。日程表上的课程名称应能唯一匹配已配置的课程。刷新 Blackboard「日程表」。工具栏图标显示采集状态，将鼠标移到图标上可看核对数量，单击可重试当前日程表请求。

本机映射保存在 `config/blackboard-course-map.local.json`。打开其他页面不触发采集。电脑或 Edge 关闭期间，GitHub Actions 仍使用 ICS 和已经上传的映射，等下次打开已登录的日程表再补充新科目。扩展开发者安装见 [Microsoft Edge 官方说明](https://learn.microsoft.com/en-us/microsoft-edge/extensions/getting-started/extension-sideloading)。

## 核对后启用上传

1. 在上传关闭时，切换到包含多条已知作业的日期范围。扩展状态会显示近期作业的科目覆盖数和冲突数。也可在项目目录运行本机只读预览，逐行与 Blackboard 日程表核对，确认正确的科目、作业和截止时间均已对应。学期内新增的其他作业也会计入覆盖数。

   ```powershell
   python -m ddl_assistant --preview-blackboard
   ```

2. 确认样本无误，且 `origin` 是自己已有的 GitHub 私有仓库 HTTPS 远程地址。安装脚本会记下当前终端可用的 `git.exe`，供 Edge 启动的 Python 进程调用。也可用 `-GitExecutable` 指定本机 Git 的绝对路径。Git Credential Manager 中需要已有对此仓库的登录和推送权限。启用当前项目的自动上传，再刷新日程表。

   ```powershell
   Set-Content -LiteralPath 'config/blackboard-course-map.publish.local' -Value 'enabled' -Encoding ascii
   ```

   Python 只在内容改变时提交作业 ID 哈希和科目名到 `blackboard-course-map` 分支。已有科目冲突时，先在 Blackboard 与本机预览核对。移除上述本机标记文件即可暂停后续上传。

3. 首次启用 `DDL Assistant` 时按下节初始化防重状态。已有状态时跳过初始化。接着手动运行并保持 `apply` 未勾选。只检查已存在的 QQ 日程时，同时勾选 `existing_only`，并在正式运行时保持该选项。确认预演结果后，再按已有的日历授权启用实际同步。实际写入后，在 QQ 及华为日历对照同一个作业只显示一次，时间与原项一致或按现有改期设置更新，标题补成 `科目名 ｜ 作业名`。截止时间来自 ICS，科目无法核对时先使用原名。QQ 日历的既有安全开关仍适用。

## 初始化防重状态

GitHub Actions 使用私有仓库的 `blackboard-sync-state` 分支记录作业的创建确认。首次部署后手动运行 `DDL Assistant`，勾选 `initialize_sync_state`，保持 `apply` 未勾选。初始化只读取 QQ，按本学期 Blackboard 作业核对日历清单和作业地址，把已经找到的日程登记到状态分支。

只要订阅中已有可核对的作业，就可以从空的专用 QQ 日历开始。这时 `creation_confirmed=0` 是正常结果。如果订阅有 7 条、QQ 已有 6 条，初始化会登记这 6 条，并记住第 7 条已知的版本和截止时间。对于有版本的作业，正式同步收到同一安排或更新版本后才会创建。QQ 清单与单条回读不一致时，初始化会报错。后续需要新增作业时，若 QQ 中还有身份无法认领的旧日程，该新增会进入 `review`，防止延期的作业重复出现在手机上。初始化时原截止已过、且核对完整清单后确认 QQ 中没有原日程的作业，延期到今天或以后即可补建。原日程身份有歧义时仍进入复核。

QQ 中的作业可以按身份认领，即使它还显示旧截止。初始化完成后，先预演即可看到需要改期的日程。若同一作业匹配到两个 QQ 副本，程序将该作业列入 `review`。写入前会再次检查副本，并使用 QQ 的 ETag 更新选中的日程。

南科大 Blackboard 可能从不同的 `bbapps` 节点导出同一项作业。同步按 Gradebook 作业编号认领原日程。初始化时，项目自带的“机器人作业截止”测试日程只有在专属路径、标题和说明都吻合时才作为测试项处理，保留在 QQ 中。

新版按 Blackboard 的 Gradebook 作业 ID 跨学期认领。以前版本的记录使用学期 ID 计算散列。升级后仍在原学期运行时，程序可以自动补上对应关系。若已经换了学期，且有旧日程未能辨认，可以在学期配置的 `[semester]` 下用 `legacy_semester_ids` 列出旧版曾使用过的全部学期 ID，例如 `legacy_semester_ids = ["2026-fall", "2027-spring"]`。这使程序可以重算旧标识，找到原 QQ 日程。身份仍有冲突的作业会进入复核。

QQ 明确拒绝新建（例如返回 `403`）后，程序将在下一次正式同步时重新核对清单再尝试写入。新建请求发出后，如果暂时无法确认结果，程序会在后续定时任务中继续回读 QQ。仅凭 `404` 会保留待确认状态。新建时会保存预期标题、起止时间和地点的摘要，即使作业已从订阅消失，也可以核对 QQ 实际保存的内容。升级前已处于待确认状态的旧记录可能缺少摘要，若订阅也已移除该作业，只能按原有的身份、截止和可用版本核对。工作流输出中的 `pending_confirmation` 是仍待确认的作业数，`creation_confirmed` 是本次完成的创建确认数。

如果 Blackboard 提供 `LAST-MODIFIED`，即使改期已关闭、标题待复核或新版截止已过，程序也会保存最新的可信日期，防止旧订阅把未来日程写回 QQ。新版日期落在下学期时，切换学期后可以使用同一版本继续处理。同批的无版本取消通知与有版本截止相冲突，或新版只有日期、无法确定时刻时，原日程进入复核。重放已见过的版本不会重新启用旧截止。取消通知或同版本的截止冲突也会保留 QQ 原日程，等待更高版本。只有标题冲突时，同版本澄清标题即可继续。同批其他作业仍可同步。对一直没有版本时间的作业，改期依据当前订阅的截止时间。

当新版只确认原截止时，`advance` 表示读回 QQ 并推进防重状态中的版本。即使 QQ 没有保留自定义版本字段，程序也能用作业身份、实际日程字段和持久状态核对结果。实际字段或显式版本与预期冲突时仍需复核或重试。

改期发出后，若 QQ 仍未确认目标内容，后续运行会以非零状态退出，并在 `confirmation_errors` 中报告。已启用的 Blackboard 同步缺少订阅地址或本地 ICS 输入时，输出 `blackboard_source_missing=1`。

GitHub Actions 的预演和正式写入都读取仓库变量 `DDL_ENABLE_RESCHEDULES`。设为 `1` 后，即使原截止已过，只要老师把截止延到北京时间今天或以后，程序也会更新已确认的 QQ 原日程。跨学期延期在切换到包含新截止日期的学期配置后生效。关闭改期时，已有日程仍保留原截止时间。

本机写入 Blackboard 作业时需要指定持久状态，包括 `--existing-blackboard-only --apply`。独立运行可用 `--blackboard-sync-state config/blackboard-sync-state.local.json`。第一次加上 `--initialize-blackboard-sync-state`，以后预演和写入都指定同一个文件。预演省略 `--apply`。同一台电脑上共用状态的写进程会在 QQ 写入及回读期间互斥。使用 GitHub 状态分支时，让同一工作流并发组负责写入。另一个主机上的本地写进程与 Actions 同时运行时，仍可能在状态预留与 QQ 接收写入之间发生竞争。

```powershell
python -m ddl_assistant --config config/semester.local.toml --check-calendar --blackboard-sync-state config/blackboard-sync-state.local.json --initialize-blackboard-sync-state
```

在项目目录执行 `python -m unittest discover -v` 与 `node --test edge-extension/test/collector.test.cjs` 可以验证合成样本。学校页面和 QQ 的实际行为以本节实测为准。
