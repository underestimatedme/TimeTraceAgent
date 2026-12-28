# TimeTraceAgent（刻迹电脑端）

给 Claude Code 和 Codex 排任务的无人值守队列，也是刻迹 iOS App 的电脑端 Runner：手机派任务，这台 Mac 用你已经登录的 `claude` / `codex` 执行。撞到限额就睡到重置时间，再用原会话续接；顺手把两个工具每个限额桶的余量采样进 SQLite。

命令是 `timetrace`，短名 `tts`，保留兼容入口 `tta`，三者完全等价。Python 3.9+，目前支持 macOS；浏览器验收使用安装包声明的 Playwright 依赖，首次使用时下载 Chromium。Apache-2.0 许可（见 `LICENSE`）；安全问题请按 `SECURITY.md` 私下报告。

## 0.6.25 交付前核对文档

远程 Git 任务会核对交付文档与本次提交。漏交的文件会留在任务副本，电脑会提示重试。详见 [交付核对和重试](docs/releases/0.6.25.md)。

## 0.6.24 中断恢复

短暂断网时重试续约，已完成的 Git 结果可以补交。符合条件的委派编辑可从原会话续接一次。详见 [恢复条件和限制](docs/releases/0.6.24.md)。

## 0.6.23 日志不记提示正文

运行日志对多行或超长的提示只写大小，Claude 回显的消息只留占位；项目记忆因此只发给 0.6.23 及以上的电脑。详见 [说明](docs/releases/0.6.23.md)。

## 0.6.22 本机队列交付检查

任务结束时会核验 Git 工作区和分支。未提交的修改会保留，后续依赖任务继续等待。详见 [交付检查与重试](docs/releases/0.6.22.md)。

## 0.6.21 项目巡检记录

`timetrace inspections` 将完整扫描点与逐条上报、建单、待复核证据分开保存。详见 [巡检及升级说明](docs/releases/0.6.21.md)。

## 0.6.20 登录检查偶尔超时，不再中断运行中的任务

电脑负载很高时，`claude auth status` 可能等满时限也没有回答。0.6.19 已放宽了等待时间，但检查仍可能超时，任务因此被判为 `billing_unverified` 停下，没提交的改动也一并丢失。0.6.20 起，正在运行的任务续租时，或结束一次运行时，如果这次检查只是超时（或租约剩余时间不够启动检查），可以沿用 10 分钟内最近一次「已用订阅登录」的结果继续。只要出现明确的否定结果（未登录、改用 API 计费等），立即停止沿用；检查过程中刚好收到否定结果也一样。沿用的结果不写缓存，启动新任务、后续轮次和会话输入仍需要自己的检查结果。靠沿用结果续租后，追加给任务的新指令要等下一次正常续租才确认，中断和审批决定不受影响。续租因此耗时 5 秒以上时，`daemon.log` 的耗时记录会写成类似 `billing check verified by reusing the answer from Ns earlier (status timed out after X.Xs)` 的样子；结束运行时沿用结果不单独记日志。

## 0.6.19 主机压力大时续租不再因登录核验超时而中断

任务运行时，电脑每次续租前都会重新运行一次 `claude auth status` / `codex login status` 核验订阅登录。主机压力大时，这个检查可能超过 20 秒。以前检查一超时就会被结束，续租也不发送，连续几次后租约到期，任务被停下，界面只显示 `billing_unverified`。0.6.19 起，持有租约时，这次检查最多可以等“租约剩余时间减 15 秒余量”（不超过 60 秒；不足 20 秒时仍按原来的 20 秒），但绝不超过租约实际剩余的时间；租约已没有剩余时间时不启动检查，直接判为未核验。只有在等待时间内得到新的“已用订阅登录”结果，才会发送续租。检查不会使用缓存，取消、租约、登录和计费门槛也都不放宽。已取消或租约已到期时不再等待检查；交互会话续租后的检查仍以旧租约的到期时间为界，旧租约过期后不能再恢复。暂缓和停止续租时，`daemon.log` 会写出检查的固定原因类别和耗时（这次没有运行检查时写 `not_run`）；续租成功但耗时超过 5 秒时，也会记一行耗时。日志只记录固定类别、退出码、异常名和秒数，不记录工具输出或登录方式等原文。

## 0.6.18 显示 Codex 任务重连进度

电脑收到 Codex 明确的重连通知时，工作项的运行记录会显示重连次数。提供方明确说明所选模型容量已满时，记录也会显示这个原因。同一次执行最多显示五条不同的重连进度，后续完成或失败按实际结果记录。

## 0.6.17 记录 Codex 测试命令的退出结果

将前端和后端测试分别交给 Codex 执行，例如单独运行 `node test_frontend.mjs` 和 `python3 -m unittest test_server`。当 Codex 为独立命令返回退出码时，新版收件文档会按工具显示退出 0 和非零的次数。上传内容仅含固定类别和计数。这些记录从升级后的新执行开始采集。

## 0.6.16：自动核对工作项的版本继承

从已有收件版本继续修改，或在同一工作项里返工时，配对电脑会按服务端指定的起点准备任务副本，交付前读取 Git 提交历史。版本接错会停止交付，原因显示在工作项里。

## 0.6.15：电脑登录过期时直接说明

服务器拒绝续期时（电脑登录已过期，或已在手机上解绑），`daemon.log` 只写一次，并提示运行 `timetrace cloud login` 重新绑定，不再每分钟写 `inventory push failed`。`timetrace agent doctor` 会向服务器确认一次登录，不再只凭钥匙串里有凭据就显示「配对: 已完成」。本机凭据保留，重新绑定后 Runner 自动恢复，不需要重启。不需要更新服务端。详见 [0.6.15 发布说明](docs/releases/0.6.15.md)。

## 0.6.14：在 TimeTrace 回答 AI 的提问

Claude Code 在派发的任务里用 AskUserQuestion 提问时，问题会出现在网页工作项里，你选好的回答会交给 Claude，它接着做。AI 的问题总是交给你回答，本机规则不会替你回答；不回答或超时时，Claude 会被提示不要替你选择。发布前没有在真实的 Claude 进程上实测这一问答，测试使用仓库内模拟的 Claude 进程；升级后可在网页「电脑与 Agent」用「试跑一次」核对。使用前需要更新配套的 TimeTrace 用户控制台和 Valley。详见 [0.6.14 发布说明](docs/releases/0.6.14.md)。

## 0.6.13 会话续跑和空闲工具接活

本地队列支持让空闲工具先接活。已有会话在原工具空闲后续跑，可用 `timetrace agent sessions --task <任务号>` 核对历次运行。详见 [0.6.13 发布说明](docs/releases/0.6.13.md)。

## 0.6.12：运行事实与 AI 自述对照

派发的运行等待验收时，电脑端会上报自己记录的运行事实：执行了多少命令，哪些被识别为测试命令、最后一条结果如何，以及这次交付改了多少文件。控制台把这些事实显示在 AI 完成说明下方。如果 AI 说已做完，而最后一条测试命令以失败结束，会标为不一致。这里只上传计数和测试运行器名称，不上传命令文字、输出和路径。使用前需要更新配套的 TimeTrace 用户控制台和 Valley。详见 [0.6.12 发布说明](docs/releases/0.6.12.md)。

## 0.6.11：AI 完成说明、本机会话记入与 AI 用量

执行步骤可在 `result.json` 里写 `report`，向控制台说明这一步的结论、没做完的事和建议复核的地方。在「设备」页打开开关后，你在已登记工作区里直接用 Claude Code / Codex 做的事（包括已有的历史会话）会记入「按日回顾」。这里只传元数据，不传对话文字，开关默认关闭。TimeTrace 派发的运行结束时，如果取得了可靠的数据，还会上报本次用掉的 token。控制台的「AI 用量」页按公开标价估算费用。Gemini CLI 和 Cursor 可通过新的 ACP 客户端登记，但不会被派发任务。这些功能需要配套更新的 TimeTrace 用户控制台和 Valley。详见 [0.6.11 发布说明](docs/releases/0.6.11.md)。

## 0.6.10 工作项 Agent 会话

在 TimeTrace 用户控制台的工作项中发起 Codex 或 Claude Code 会话。你可以换到手机浏览器继续发送指令、处理单次审批，并在原工作项验收。执行使用同一隔离 Git 工作树，空闲时可沿用厂商会话只读追问。使用此功能需要配套的 TimeTrace 用户控制台和 Valley。详见 [0.6.10 发布说明](docs/releases/0.6.10.md)。

## 0.6.9：委派前可核对实际 Git 分支

执行端会上报已登记 Git 仓库的分支和提交，以及项目父目录中受支持的独立 Git 子仓库的检出信息。配套 TimeTrace 控制台显示上报时间。升级沿用现有配对和工作区。详见 [0.6.9 发布说明](docs/releases/0.6.9.md)。

## 0.6.8：停止队列不再丢下工具进程，`--after` 真正等父任务，被拒收的结果不再无限重发

- `timetrace run` 收到 Ctrl-C／SIGTERM 后确认工具进程组已退出才退出；任务记为 `failed`（`interrupted (SIGTERM): tool stopped`），不会自动重跑，不计入熔断，`timetrace retry <id>` 在原会话续跑。无法确认时写 `待核对` 并保持槽位封住。
- `--after` 的任务在父任务 `done` 之前一直 `pending`；父任务失败时不再把它标成失败，`timetrace retry <父任务>` 通过后才按顺序启动，直接 `retry` 子任务也越不过父任务。见 [docs/queue-dependencies.md](docs/queue-dependencies.md)。
- Valley 对同一批结果连续 5 次回复 HTTP 409 后，Runner 停止自动发送这一批（原始事件原样保留，不算已送达，也不算废弃）；`timetrace agent doctor` 会说明，`timetrace agent retry-results` 可手动重发。库存新增匿名的 `health.outbox` 汇总。见 [结果上报被拒收](docs/result-upload-refusals.md)。

不需要升级服务端，执行协议仍为 2；数据库只新增一张表和一个带默认值的列，0.6.7 及更早版本仍可读写。详见 [0.6.8 发布说明](docs/releases/0.6.8.md)。

升级：`brew update && brew upgrade timetraceagent`，然后在任务结束后执行 `timetrace agent install` 和 `timetrace agent doctor`。

## 0.6.7：可关闭 Claude 余量嗅探

`timetrace config set claude.quota_probe false` 会关闭 Claude 后台余量查询和 TimeTrace 的 Claude 状态栏采集。设置保存在 `~/.timetrace/config.json`，Homebrew 升级会沿用。Codex 余量查询和 Claude 任务执行继续可用。详见 [0.6.7 发布说明](docs/releases/0.6.7.md)。

升级：`brew update && brew upgrade timetraceagent`，然后在任务结束后执行 `timetrace agent install`。

## 0.6.6：审批请求走独立的回报通道

新的审批请求不再排在其他慢上传后面：每个运行中的任务有一条独立通道，请求一产生就入队，并连同该次执行尚未确认的事件一起上传（单次 2.5 秒超时、立即重试一次，同一次执行最多 3 个上传同时进行），不再占用全局上传锁。未能发出的事件按原有退避继续重试；服务端拒绝（HTTP 409）时仍然只保留、低频重试、不丢弃。事件内容、序号和协议不变，服务端无需先升级，执行协议仍为 2。Agent 日志新增 `slow upload` 与 `approval request waited` 两类耗时行（只含耗时和任务编号），用来判断慢在本机还是服务端。服务端本身变慢或不可用时，本机无法更快送达。详见 [0.6.6 发布说明](docs/releases/0.6.6.md)。

升级：`brew update && brew upgrade timetraceagent`，然后执行 `timetrace agent install` 和 `timetrace agent doctor`。

## 0.6.5：本地队列可与在线 Agent 并存，登录诊断更准确

- `timetrace run` 现在可以在在线的 `timetrace agent run` 旁边运行本地队列，两边共用执行槽位，合计不超过上限；Agent 与并存队列对 `agent.lock` 持共享锁，0.6.4 及更早版本的 `timetrace run`／`timetrace agent run`（独占加锁）因此在新版本在线期间拿不到锁，不会重置或重复运行正在执行的任务。**Agent 和队列都要先升到 0.6.5**；旧版 Agent 在线时队列拒绝并存。升级顺序、回滚和暂停状态的处理见 [docs/queue-beside-agent-upgrade.md](docs/queue-beside-agent-upgrade.md)。
- `timetrace agent doctor` 区分「未登录或登录已失效」「计费方式不符」和「无法核验」，并给出对应的登录命令。

不需要升级服务端，执行协议仍为 2。详见 [0.6.5 发布说明](docs/releases/0.6.5.md)。

## 0.6.4：复制任务结果文件不再被当成访问凭据

AI 在工作副本里把结果写到 `.timetrace/out/`。以前用 `cp`、`mv` 等命令按相对路径处理这些文件时，会被误判为“访问凭据”而拒绝；用读写文件工具却可以。0.6.4 起，相对路径的 `.timetrace/out`（及 `.timetrace/out.prev-*`）视为工作副本内的路径；原本需要批准的命令仍需批准。`~/.timetrace`、`.timetrace` 下的其他文件、先切换目录的命令以及指向工作副本外的符号链接仍一律拒绝。不需要升级服务端。详见 [0.6.4 发布说明](docs/releases/0.6.4.md)。

## 0.6.3：执行中续租偶尔失败不再结束 AI 进程

AI 进程运行时，续租请求或登录/计费检查偶尔失败一次（网络抖动、`claude auth status` 超时等），以前会立刻结束进程、删除断点，一步执行到一半就作废。0.6.3 起，只要当前租约还剩 15 秒以上就继续运行并重试；真正到期、被取消或电脑端停止时才结束。每次暂缓和结束都会把原因写进 `daemon.log`。不需要升级服务端。详见 [0.6.3 发布说明](docs/releases/0.6.3.md)。

## 0.6.2：中断后没留断点的步骤可以重试

一步执行到一半被中断、又没留下断点时，电脑端为避免重复执行会拒绝重新开始。0.6.2 起这类拒绝报为“失败”（以前是“等待输入”，网页上没有任何处理入口），你在网页上确认旧进程已停止并重试后，电脑端会从头执行这一步。需要配合同期发布的服务端。详见 [0.6.2 发布说明](docs/releases/0.6.2.md)。

## 0.6.1：Codex 任务可按域名联网

新增 `codex.network_domains`，让 Codex 任务能访问指定域名，例如发布到 App Store 时的 `*.apple.com`。默认仍然断网，不设置就没有任何变化，也不需要升级服务端。Codex 没有逐条命令审批，清单不为空时，这台电脑上的所有 Codex 任务都能访问这些域名，所以不发布时请留空。详见 [0.6.1 发布说明](docs/releases/0.6.1.md)。

升级：`brew update && brew upgrade timetraceagent`，然后执行 `timetrace agent install` 和 `timetrace agent doctor`。

## 0.6.0：MCP 接入与正式 Runner 修复

包含已安装正式版本的心跳恢复、成果上传隔离、手动放弃成果的持久审计，以及 Claude Code / Codex 派活中的 MCP 接入。任务访问随 attempt 和 lease 失效；临时配置使用 0600 权限并在运行结束后清理。MCP 令牌不放进命令参数，运行日志与上传成果会脱敏；持有 MCP 访问的 Codex 任务关闭 shell snapshot，避免环境令牌被持久化。

在 [TimeTrace 用户控制台的 AI 连接](https://timetrace.atlaspaces.com/workspace/connections) 查看客户端接入指引。派活任务自动绑定对应访问；成果仍由用户验收，AI 没有验收工具。完整验证范围和局限见 [0.6.0 发布说明](docs/releases/0.6.0.md) 与 [真实 MCP 联调记录](docs/mcp-e2e-2026-11.md)。用户配置的其他 Claude MCP 服务器仍会加载，大型工具目录可能消耗较多上下文。

先升级配套服务端，再更新已有安装并重启同一个 Runner：`brew update && brew upgrade timetraceagent`，然后执行 `timetrace agent install` 和 `timetrace agent doctor`。已有配对与数据保留；首次安装使用 `brew install underestimatedme/timetrace/timetraceagent`。历史版本说明保留在下方。


## 0.5.7：首次配置、交付证据与发布闭环

公开安装与线上配置能力对齐。已有配对、项目目录和模型设置在升级后保留：

```sh
brew update
brew upgrade timetraceagent
timetrace agent install
timetrace agent doctor
```

首次安装用 `brew install underestimatedme/timetrace/timetraceagent`，再运行 `timetrace setup`。如果通过 pipx 安装，使用 `pipx install --force "git+https://github.com/underestimatedme/TimeTraceAgent.git@v0.6.3"`；不要混用两套后台服务。

长来源日志在独立复核副本中提供脱敏分段和哈希；摘要明确未展示范围，缺失证据不能推定通过。Python 基础模板只检查语法，不执行脚本，也不声称功能测试已通过。

[固定命令发布与回滚](docs/RELEASE-LIFECYCLE.md) 支持准备、具体方案授权、健康检查、失败回滚和恢复验证。服务端每日项目巡检复用现有开发状态采集，不需要浏览器一直打开。

## 0.5.1：电脑唯一标识

同一台 Mac 的绑定使用固定的应用设备标识，与电脑名称、二维码和登录凭据分别保存。改名、重启、CLI 升级和重复取码不会创建新标识；读取不到硬件标识时，本地持久保存随机标识。硬件 UUID 的原文不会上传，设备标识本身也不是登录凭据。

同一账号下同一设备只允许一个有效绑定，重复绑定会明确提示使用现有绑定或先在手机解绑；同名的不同电脑仍可分别绑定。已有绑定通过新版 Runner 的已登录库存上报登记设备标识，不需重新配对。旧记录缺少可靠标识，不能按名称自动合并，请在手机确认后解绑多余记录。

服务端启用设备标识校验后，新绑定需要 0.5.1 或更新版本；旧版的已有登录仍可使用。0.5.1 已发布到 GitHub Release 与 Homebrew；升级用 `brew upgrade timetraceagent`。

## 0.5.0 起：手机数字确认绑定

配合刻迹 iPhone 新版（0.3.0 起）。绑定分三步：电脑展示二维码或 8 位码 → 手机核对这台电脑并显示 4 位随机数字 → 在电脑终端输入这组数字，服务端确认后才绑定。数字保留前导零，5 分钟内有效，最多错 3 次；取消或重新取码会让旧数字失效，第三次输错后锁定，需要重新开始。`setup --yes` 只省略安装选择，绑定时仍要输入手机数字。

新版刻迹 App 使用这种绑定；已经绑定的电脑升级后保持绑定。

AI 步骤可以把文件作为交付物：在 `.timetrace/out/result.json` 里声明 `{"kind": "file", "ref": "dist/xxx.zip"}`，电脑端只读取工作区内的普通文件（不跟随符号链接、不读 `.git`），单个不超过 20MB、每次最多 5 个，上传后手机上可以下载核对；读不到或上传失败的文件会被跳过并在完成说明里注明。

同一个 `result.json` 还可以写 `report`，交代这一步做得怎样：`{"verdict": "success|needs_review|blocked", "summary": "…", "unfinished": ["…"], "review_focus": ["…"]}`。电脑端先脱敏再截断（摘要最多 1000 字，`unfinished` 和 `review_focus` 各最多 10 项、每项最多 300 字，空项和非文字项单独略过），随结果交给 Valley；结论不在这三个值之内或字段类型不对时忽略整个 `report`（结果其余部分照常），并在完成说明里注明。控制台把它作为 AI 的自述显示，不改变验收结论。

`cloud logout` 用 Keychain 里的 refresh 凭据在服务端撤销，可以重复执行或在丢回执后重试；没确认成功时返回失败并保留凭据，收到明确的撤销回执才删本机 Keychain。手机端解绑会让这台电脑的凭据随之失效。

## 快速开始

首次使用请看 [安装、绑定与第一个任务](docs/getting-started.md)。

```sh
brew install underestimatedme/timetrace/timetraceagent
tta setup                          # 检查工具 → 登记仓库 → 扫码绑定手机 → 安装后台 Runner
```

## 手机远程派发（Valley Runner）

Claude/Codex 的登录凭据不会上传：iPhone 只把任务发给 Valley，本机 `timetrace agent` 通过出站 HTTPS 领取任务，再调用当前 macOS 用户已经登录的 CLI。

```sh
timetrace cloud login                    # 终端显示二维码，在刻迹「我的电脑 → 绑定新电脑」扫描后确认
timetrace workspace add ~/code/TimeTrace # 只显式开放这个仓库
timetrace agent doctor                   # 检查配对、CLI 和工作区
timetrace agent sessions                 # 按最近更新时间列出本机保存的会话、任务、工具和保存原因
timetrace agent sessions --json          # 同一份清单的 JSON 输出
timetrace agent run --once               # 联调一轮
timetrace agent install                  # 安装并启动登录用户的 LaunchAgent
```

`timetrace cloud login` 打印的二维码内容是 `timetrace://pair?code=<8 位码>&name=<电脑名>&platform=darwin&v=2`：包含本次配对码与电脑展示信息，不包含长期凭据。手机核对电脑后显示 4 位数字，需在电脑输入并完成服务端确认才会生效。配对码也应保密。也可以用系统相机扫描（会打开刻迹 App）；扫不了码时，复制二维码下方的配对链接在 iPhone 上打开，或在「我的电脑 → 绑定新电脑」里手动输入 8 位码。

二维码用半块字符绘制（两行模块占一行文字，约 49×25 字符，80 列终端放得下），四周留 4 个模块的静区。彩色终端里强制白底黑码，与终端主题无关；设置了 `NO_COLOR`、`TERM=dumb` 或输出不是终端时改为不带颜色的反相字符（适合深色背景的终端）。上方框内的「2 分钟内有效（剩余 1:45）」每秒原地刷新，不会重印二维码；过期后自动换新码，最多 5 轮。一个账号可以绑定多台电脑，在手机「设备与授权」里重命名或解绑。

Runner refresh token 存在 macOS 登录 Keychain（service `com.atlaspaces.timetrace.runner`）；access token 15 分钟轮换。每个远程任务仍进入独立 worktree，且 push 被禁用。电脑关机、休眠或未登录时，Valley 只保留排队任务，不会在云端接管本地代码或账号。

## 常规远程任务的控制、审批与电脑状态（协议 2，0.4.0 起）

- **中断**：手机上点「中断」后，电脑结束该任务的进程组，保留 worktree 和分支并写 checkpoint；手机点「继续」（可带补充指令）时在同一会话里接着做。
- **追加指令**：Claude 任务运行中直接写入会话（stream-json 输入）；Codex 在本轮结束后以 `codex exec resume` 在同一个作业里执行，沙箱参数不变，零付费核验照常。
- **审批**：Claude 需要权限时先按本机规则判断——工作副本内的读写和只读命令（`git status/diff/log`、`ls`、`cat` 等）自动允许；`git push`、改远端或其他分支、写工作副本以外、读凭据目录一律拒绝（手机批准也不能放行）；其余推到手机，10 分钟没人处理即拒绝。「本任务内同类都允许」只在本作业有效。等待审批不计入任务超时，租约照常续期。
- **暂停接活**：`timetrace agent pause` / `timetrace agent resume`。本机暂停优先，手机无法解除；正在运行的任务不受影响。
- **立即同步**：在这台 Mac 上重新登录 Claude / Codex 后运行 `timetrace agent sync`，后台 Runner 会在下一轮循环里重新核验登录、刷新自检并上报工具清单（即使没有变化），不用等 5 分钟的定时上报，也不用重启 Runner；正在运行的任务不受影响，额度仍按原节奏上报。命令最多等 120 秒（`--timeout` 可改），通常半分钟左右完成，主要取决于 Valley 接收上报的速度。
- **防休眠**：有任务运行时启动 `caffeinate -i -w <pid>`（只阻止空闲睡眠，合盖仍会睡），没有任务时结束；配置 `prevent_sleep: false` 关闭。
- **自检**：启动时、每 10 分钟、任务失败后检查 Claude / Codex 登录、工作区所在磁盘剩余空间（不足 1 GB 时不接新任务）、各工作区状态，随工具清单上报，手机据此显示「为什么不接活」。
- **Codex 重置机会**：每 10 分钟短时启动 `codex app-server` 读取 `account/rateLimits/read` 里的 `rateLimitResetCredits`（只读，读不到时上报「未知」而不是 0 次）。刻迹从不使用重置（不调用 `account/rateLimitResetCredit/consume`），请在官方客户端里自己操作。
- **审计日志**：`~/.timetrace/audit.log`（权限 0600，只追加的 JSON 行）记录暂停 / 恢复 / 中断 / 追加 / 审批决定 / 版本拒绝。
- `timetrace agent doctor` 显示电脑端版本与协议版本、暂停状态、自检结果和 Codex 重置机会。

## 远程任务的产出在哪里

每个手机派发的任务都在 `~/.timetrace/worktrees/<id>/` 里的独立分支（`timetrace/<id>`）上执行并提交；主仓库的工作区不动，也不会推送。
验收通过后要不要合并回主分支，目前需要你在电脑上自己 `git merge timetrace/<id>`（0.1 不做自动合并）。
Codex 的 workspace-write 沙箱只额外放行提交所需的几处 git 元数据：本 worktree 的管理目录（`.git/worktrees/<id>`）、`.git/objects` 和分支 ref 所在目录（`refs/heads/timetrace`）。主仓库的 `.git/config`、hooks 和其他分支都不可写，沙箱内也没有网络。

### 非 Git 工作区（素材文件夹）

项目父目录需明确登记，可在同一台电脑添加多个：

```sh
timetrace workspace add ~/code --kind project_root --name App项目
timetrace workspace add ~/videos --kind project_root --name 视频项目
timetrace workspace list
timetrace agent doctor
```

在手机目标中选择电脑和父目录，再填写项目目录名（例如 `sleepearlier` 或 `旅行 视频`）。父目录不能直接执行任务。首次执行会在缺失的子目录创建独立 Git 仓库和初始空提交；已有独立 Git 仓库直接复用，已有普通目录按下述文件夹工作区方式执行。聊天、复核、检查和续跑不会创建缺失子目录。目录名必须为一层，最长 128 个 Unicode 字符、255 个 UTF-8 字节；拒绝隐藏名称、路径分隔符、控制字符及跨平台保留名称。符号链接和 Git worktree 不能作为项目目录。

项目父目录只上报直接子目录名、类型和少量 README 上下文，不上报本机完整路径。每个父目录最多 500 个项目候选；README 最多 2048 字节/项目、65536 字节/父目录。隐藏、缓存、构建、`timetrace-out`、符号链接、Git worktree 和含嵌套仓库的普通目录会排除；扫描不完整时手机不能导入全部。Agent 库存包含 `project_directories_version: 1`，以便手机判断是否支持。

`timetrace workspace add <路径>` 自动判断类型：目录里有 `.git` 就是 Git 仓库，否则登记为文件夹工作区（`--kind git|folder` 可强制）。文件夹工作区没有 worktree、分支和提交：每个任务在 `<文件夹>/timetrace-out/<名称>/` 里执行（名称为任务下发的 `output_name`，否则为计划 id），AI 只能写这个目录，素材只读。运行前后电脑端对 `timetrace-out/` 以外的文件做路径 / 大小 / 修改时间快照比对，任何改动都会让任务失败并列出被改动的文件（最多 20 个）；文件超过 50,000 个时只校验顶层两级。完成后自动登记一个 `folder` 产出物（输出目录的文件清单）。

并行数按工具计：`timetrace config set max_parallel_per_tool.claude <1-8>`、`max_parallel_per_tool.codex <1-8>`（默认各 2，Claude 与 Codex 的任务同时跑）；`max_parallel <1-8>` 是整台电脑的总上限（默认 0 = 各工具之和；设为 1 即逐个执行），两者都随工具清单上报给 Valley。同一 Git 仓库的多个任务各自在独立 worktree 里并行（只有创建 worktree 那一步串行）；拆分出的子任务使用服务端下发的分支名加上任务后缀 `timetrace/<阶段>/<子任务>-<8 位>`（每个任务独占一个分支；不合法时回落到 `timetrace/<id>`，与已有分支前缀冲突时直接报错）。文件夹工作区同一时刻只跑一个任务。

### 验收：AI 复核与自动检查

步骤选「AI 复核」时，Valley 下发 `review_turn` 作业：电脑端从该步骤的分支拉一个**只读的独立副本**（`~/.timetrace/reviews/<作业>`，detached，用完即删；文件夹工作区直接用该步的 `timetrace-out/<名称>/`），在里面按对话的只读参数运行 AI，提示为服务端给的验收标准和产出清单加上本机算出的 `git diff --stat` 摘要（≤ 8 KB）。AI 在最后回复里给出 `{"verdict":"pass|fail","reasons":[…]}`；解析不出来时回传 `verdict: "invalid"`，绝不当作通过。

步骤选「自动检查」时，只引用检查的**名称**；命令只在这台电脑上登记：

```sh
timetrace workspace check add TimeTrace unit -- python3 -m unittest discover -s tests
timetrace workspace check add TimeTrace build -- sh -c "npm ci && npm test"   # 需要 shell 就显式写 sh -c
timetrace workspace check list [TimeTrace]
timetrace workspace check remove TimeTrace build
```

名称是 `[a-z0-9_-]{1,40}`，命令按参数列表直接执行（不经过 shell），清单只向 Valley 上报名称。`check` 作业在该步骤分支的独立副本（`~/.timetrace/checks/<作业>`，用完即删）或文件夹工作区的输出目录里运行，超时 30 分钟，环境里去掉 AI 工具的凭据 / 端点变量（`ANTHROPIC_*`、`OPENAI_*`、`CLAUDE*`、`CODEX_*` 等）和名字像密钥的变量（`check_env_keep` 可以保留个别需要的，`check_env_drop` 可以再去掉），回传退出码、耗时和脱敏后的输出末尾（≤ 16 KB）。服务端找不到本机登记的名称时判失败「本机没有这个检查」。**注意：** 检查会在你的账号下、不经沙箱地运行分支里 AI 写的代码（测试、构建脚本），只给你本来就会在本机跑它们的仓库登记检查。

`timetrace agent doctor` 会打印每个工具的套餐等级和实时额度，和手机「你的 AI」页应显示的一致，用来现场对照。

## 0.5.2 发布准备

0.5.2 包含只读开发状态采集、Git 读取失败时的正确报告，以及多电脑时间偏差导致事件回执失败的修复。先部署包含 `server_now` 的 Valley 服务端，再升级 Agent。旧服务端缺少该字段时仍使用本地时间；已持久化的事件保持原时间戳，系统时钟仍应同步。

此版本正在准备发布；下面的安装命令仍指向已发布的 0.5.1。发布和 Homebrew 更新完成后再切换安装指引。升级不要求重新绑定电脑。详情见 [0.5.2 发布清单](docs/releases/0.5.2.md)。

## 安装

三种方式，任选其一：

```sh
# 1) Homebrew（推荐）；升级用 brew upgrade timetraceagent
brew install underestimatedme/timetrace/timetraceagent

# 2) pipx：直接从 GitHub 的发布 tag 安装；升级时把 tag 换成新版本再加 --force
pipx install "git+https://github.com/underestimatedme/TimeTraceAgent.git@v0.6.3"

# 3) 从源码运行：把启动脚本软链到 PATH 里（改代码立即生效）
git clone https://github.com/underestimatedme/TimeTraceAgent.git && cd TimeTraceAgent
ln -s "$(pwd)/bin/timetrace" /usr/local/bin/timetrace      # 或任何在 PATH 里的目录
ln -s "$(pwd)/bin/timetrace" /usr/local/bin/tta            # 可选：短名

tta --version
```

后台 Runner（`tta agent install`）记住的是安装时的命令路径：用方式 3 时不要再移动或删除这个目录。

数据目录默认 `~/.timetrace/`（可用环境变量 `TIMETRACE_HOME` 覆盖，权限固定为 0700）：`timetrace.db`、`config.json`、`logs/`、`inbox/`、`worktrees/`。

## 设置向导 `timetrace setup`

一条命令走完首次配置，每一步都复用对应的子命令：

1. 检查 `claude` / `codex` 是否安装、是否通过零付费核验（同 `timetrace agent doctor`）；
2. 登记允许远程任务使用的 Git 仓库（同 `timetrace workspace add`，可登记多个，回车结束）；
3. 与手机绑定：终端显示二维码，用 App「你的 AI → 扫码绑定」扫描（同 `timetrace cloud login`）；
4. 安装并启动后台 Runner LaunchAgent（同 `timetrace agent install`），找到 `claude` 时再问一次是否安装 Claude Code 状态栏钩子（默认是）。

脚本化安装可以用参数代替提问：

```sh
timetrace setup --repo ~/code/TimeTrace --yes            # 登记仓库、绑定、安装 LaunchAgent，全部取默认
timetrace setup --repo ~/code/a --repo ~/code/b --no-pair --no-agent --no-statusline --yes
```

已绑定的电脑不会被 `--yes` 重新绑定；输入结束（EOF）视为跳过。

## 隐私与数据流向

```
iPhone ──任务──▶ TimeTrace 云（Valley）◀──出站 HTTPS 轮询── timetrace agent（你的 Mac）──▶ claude / codex（本机登录）
```

- **离开本机的**：电脑名、登记仓库的文件夹名和默认分支名（不含绝对路径）、工具名/套餐等级/零付费核验结论、额度百分比与重置时间；
  任务事件的状态、错误信息、模型最后一条回复的前 1000 字，以及（`upload_output_tail` 为 true 时）运行日志末尾最多 8000 字节；
  一次运行结束（完成、失败、被中断、等额度、取消或停止）时，本次运行用掉的 token 数（输入、输出、缓存读取、缓存写入四个数）与模型名，用于「AI 用量」统计。
  所有文本在写入本地待发队列之前先做密钥脱敏（`timetrace/redact.py`：AWS/阿里云 AccessKey、GitHub/OpenAI/Anthropic/Slack/Google token、JWT、PEM 私钥、`xxx_TOKEN=…` 之类的赋值、Bearer 头、URL 里的密码）。
- **额度读取**：Claude Code 的 OAuth access token 只发给 `https://api.anthropic.com/api/oauth/usage`（与 Claude Code 自己的 `/usage` 相同的调用）。
- **从不离开本机的**：Claude/Codex 的登录凭据与 API key、仓库文件与 diff、任务分支（从不推送）、完整运行日志。
- 不想上传任何运行输出：`timetrace config set upload_output_tail false`。脱敏是尽力而为，识别常见格式；仓库里有特殊格式的密钥时建议关掉。

完整的威胁模型和审查结论见 `docs/SECURITY_REVIEW.md`，数据清单见 `SECURITY.md`。

## 本机 AI 会话记入（默认关闭）

你在终端或桌面端直接用 Claude Code / Codex 做的事，可以记入 TimeTrace 的「按日回顾」。这个功能**默认关闭**，只在你于 TimeTrace 网页的「设备」页打开开关后生效；Runner 每次心跳读取开关，关掉后立即停止扫描和上传（已上传的记录在同一页面删除）。

- **读取范围**：只读 `$CLAUDE_CONFIG_DIR`（缺省 `~/.claude`）下的 `projects/*/*.jsonl` 和 `$CODEX_HOME`（缺省 `~/.codex`）下的 `sessions/**/rollout-*.jsonl`；这两个目录本身或其中的 `projects` / `sessions` 是符号链接时不读，目录内的符号链接也不跟随；不读凭据文件（`.claude/.credentials.json`、`.codex/auth.json`）。超过 64 MB 的文件跳过；每 5 分钟（与额度上报同一个定时）最多处理 200 个有变化的文件，未变化的文件不重读。
- **上传什么**：每段会话一条元数据——来源工具、会话 id 的 SHA-256 摘要（id 本身不上传）、所属工作区、用得最多的模型名、git 分支、起止时间、提问次数、四项 token 合计、改动过的文件**数量**。
- **不上传什么**：任何对话文字，连标题也不上传（记录里的标题始终为空；提问内容只在本机用来区分你的提问和工具自动插入的消息，不保存）；命令输出、文件路径与文件内容；工作目录不在 `timetrace workspace add` 登记的工作区之内的会话；TimeTrace 自己派发的运行（避免和执行记录重复计算）；Codex 的子 Agent 线程。
- Runner 会暂缓读取可能属于当前任务的会话文件，并继续处理较早的文件。`timetrace agent doctor` 显示上次上传时间及本轮暂缓的文件数。

## 用法

```sh
timetrace status                      # 各桶余量、重置倒计时、绑定约束（Codex 实时读，Claude 取最近采样）
timetrace add "重构 payment 模块的错误处理" --repo ~/code/paycore --tool claude
timetrace add "给上一步写单测" --repo ~/code/paycore --after 1 --any-tool   # 等 #1 通过后才启动
timetrace add "..." --repo ~/code/x --on-success "列出还需要补的重构点，每条一个任务"
timetrace ls [--all]
timetrace run [--once]                # 守护循环；--once 只跑一轮
timetrace logs 1 [-f]
timetrace retry 1 [--fresh]           # failed/blocked → runnable；--fresh 丢弃会话重来
timetrace rm 1
timetrace events [--type task_blocked]
```

任务状态：`pending → runnable → running → blocked → done / failed`。`blocked` 会自动恢复，`failed` 需要人看。

`timetrace run` 收到 SIGINT（Ctrl-C）或 SIGTERM 时：不再认领新任务；正在执行的工具所在的进程组先收到 SIGTERM，2 秒后仍未退出就 SIGKILL，并在有限时间内确认它（及它启动的子进程）已退出，调度器才退出。确认之后，这一轮 run 写上结束信息，任务变成 `failed`、说明为 `interrupted (SIGTERM): tool stopped`（保留会话，不计入熔断的失败次数），槽位锁正常释放。**重启不会自动重跑它**：其他独立任务照常运行，`--after` 它的任务继续等待；你确认后 `timetrace retry <id>` 才会在原会话里续跑，且只启动一个工具进程。信号到来时工具恰好已经正常完成的，仍是 `done`，不会改成中断。重复发信号等同一次停止。“确认”只认内核明确回答进程组不存在（ESRCH）；进程组仍在，或回答 EPERM（组存在但无权对它发信号）及其他任何错误，都按未确认处理。若超时仍无法确认工具已退出，不会写“已停止”：任务说明含 `待核对`，槽位锁保持封住（沿用既有的人工清除规则），`timetrace run` 以退出码 1 结束。`kill -9` 之类的硬杀没有任何机会写记录：任务会留在 `running`。下次启动时它的原记录收尾为 `待核对`（没有退出码；工具是否还在运行无法证实，所以也不宣称它已停止），任务变成 `failed`，会话和工作树保留，**不会自动续跑**：槽位上有没有崩溃标记都一样——没有标记不等于已授权（标记只是某些崩溃碰巧留下的，换机器、被人清掉或来自旧数据库的情况都可能没有）。其他独立任务照常运行，`--after` 它的任务继续等待；你确认没有进程仍在写它的工作树后，`timetrace retry <id>` 才会在原会话、原工作树里续跑。槽位上若留有崩溃标记，它原样保留，retry 之后锁仍会拒绝第二个工具（`manual recovery required`），须按提示人工核对并清除后才会运行；槽位正被某个进程持有时则是 `deferred (runner busy)`。

本机队列会在工具报告成功后核对任务分支和 Git 工作区。若仍有未提交的修改、新文件，或无法核验分支，任务会显示 `failed`，并保留工作区和会话。此时不会触发成功钩子或启动依赖任务。检查改动后可用 `timetrace retry <任务编号>` 继续。只读任务可以正常结束，Git 忽略的文件和 Runner 的结果目录不影响交付判定。

`--after` 的任务在父任务 `done` 之前一直是 `pending`（`ls` 显示 `等待前置工作 #N（…）`）：父任务失败时它不会被标成失败，`timetrace retry <父任务>`（同一工作树和会话）通过后才按顺序启动；直接 `retry` 子任务也不会越过父任务。规则和新旧版本混用见 [docs/queue-dependencies.md](docs/queue-dependencies.md)。

本地队列每轮按优先级寻找可执行的任务。已绑定 Claude 或 Codex 会话的任务等原工具空闲，后面可用另一工具的任务可以先执行。未指定工具的新任务遇到工具繁忙时，会在同一轮尝试有剩余额度或额度未知的另一工具。并行 Runner 收到云端空队列答复后，正在运行的任务一结束，就会再向 Valley 领取一次。

## 守护进程

前台：`timetrace run`（本地队列）或 `timetrace agent run`（手机远程派发）。后台用 launchd：

在线 Agent 常驻时，`timetrace run` 会在它旁边运行本地队列，并与 Agent 共用执行槽位：只拿总槽 0 和该工具的槽 0（任何 Agent 配置都有这两个，不用猜在线限额），所以 Agent 有任务占着这两个槽时队列会等待；两边合计不会超过上限，也不用停止 Agent。并存靠 `agent.lock` 的共享锁：Agent 与并存的队列都持共享锁，0.6.4 及更早版本的 `timetrace run`／`timetrace agent run` 是独占加锁，只要有新版本在线就拿不到，不会重置或重复运行正在执行的任务。**旧版 Agent 在线时队列不会并存**，会报 `another timetrace agent is already running`，须先升级 Agent，步骤与回滚见 [docs/queue-beside-agent-upgrade.md](docs/queue-beside-agent-upgrade.md)。两个本地队列不会同时运行。

```sh
timetrace agent install              # 写入 ~/Library/LaunchAgents/com.atlaspaces.timetrace.agent.plist 并加载
tail -f ~/.timetrace/daemon.log
launchctl kickstart -k gui/$(id -u)/com.atlaspaces.timetrace.agent   # 改配置后重启
```

`launchd/com.atlaspaces.timetrace.agent.plist` 是同样内容的模板，手工安装时把 `__TIMETRACE_BIN__`、`__HOME__` 换成实际路径。

## 故障排查

### 控制台显示电脑离线，但 Runner 在运行（电脑登录已过期）

服务器拒绝续期时（电脑登录已过期，或已在手机上解绑），`daemon.log` 只写一次：

```text
电脑登录已过期或已在手机上解绑：服务器拒绝续期，暂停领取任务和上报。运行 timetrace cloud login 重新绑定；…
```

之后 Runner 不再每分钟报错：每分钟只检查钥匙串里有没有新的绑定，被拒的凭据最多每 5 分钟到 1 小时（逐次加倍）再向服务器确认一次。`timetrace agent doctor` 会向服务器确认一次，显示 `配对: 登录已过期或已在手机上解绑 → 运行 timetrace cloud login 重新绑定`；连不上服务器或服务器出错时只说明这次没能确认，不会判为过期。

运行 `timetrace cloud login` 扫码并输入手机上的 4 位数字。本机凭据不会被删除，重新绑定沿用原来的电脑记录；运行中的 Runner 一分钟内自动用上新登录，日志写一行「电脑登录已恢复」，不需要重启。

### 手机上看不到 claude / codex（「工具未检测到」）

launchd 启动 Runner 时不读你的 shell 配置，PATH 是固定的。通过 npm/nvm、Volta、bun、pnpm、mise、asdf 安装的
`claude` / `codex`（以及它们依赖的 `node`）在终端里能用，后台 Runner 却找不到。

`timetrace setup`、`timetrace agent install` 和 `timetrace agent doctor` 会自动处理：

1. 用登录 shell 查找（`$SHELL -lic 'command -v claude'`，8 秒超时），找不到再扫描常见位置：
   `~/.local/bin`、`~/.claude/local`、`/opt/homebrew/bin`、`/usr/local/bin`、`~/.volta/bin`、`~/.bun/bin`、
   `~/.npm-global/bin`、`$(npm config get prefix)/bin`、`~/Library/pnpm`、`~/.local/share/pnpm`、
   `~/.local/share/mise/installs/*/*/bin`（含 `latest`）、`~/.local/share/mise/shims`、`~/.asdf/installs/*/*/bin`、
   `~/.asdf/shims`、`~/.nvm/versions/node/*/bin`（新版本优先）、`/Applications/Codex.app/Contents/{Resources,MacOS}`；
2. 找到的绝对路径记为 `claude.bin` / `codex.bin`（标记为自动发现，之后会随 node 升级重新解析；你用
   `timetrace config set` 显式设置的值永远不会被覆盖）；
3. `agent install` 生成的 LaunchAgent PATH 在原有缺省目录之外，加入每个工具所在目录，以及 `node` 所在目录
   （npm 装的 CLI 是 `#!/usr/bin/env node` 脚本，node 也必须在 PATH 上；优先用和工具装在一起的那个 node）。

`timetrace agent doctor` 对每个工具分别列出：终端（登录 shell）里找到的路径、后台 Runner（LaunchAgent 的 PATH）
能否找到、版本、零付费核验结论和原因；两者不一致时给出修复命令。它还会显示 LaunchAgent 是否已安装/正在运行，
以及 Runner 上次上报工具清单和额度的时间。仍然找不到时：

```sh
timetrace config set claude.bin /path/to/claude
timetrace agent install
```

### 工作区为 0

没有登记仓库时手机无法派发远程任务（`timetrace workspace add <path>` 登记），但工具清单和额度照常上报，
手机上仍能看到这台电脑的工具和剩余额度。

## 配置 `~/.timetrace/config.json`（都是可选项，下面是缺省值）

```json
{
  "cloud_base_url": "https://apis.atlaspaces.com/timetrace/api/v1",
  "interval_sec": 30,
  "jitter_sec": 300,
  "default_block_sleep_sec": 3600,
  "circuit_breaker_failures": 3,
  "circuit_window_mins": 300,
  "allowed_repos": [],
  "hook_max_tasks": 5,
  "upload_output_tail": true,
  "max_parallel_per_tool": {"claude": 2, "codex": 2},
  "max_parallel": 0,
  "check_env_drop": [],
  "check_env_keep": [],
  "prevent_sleep": true,
  "claude": {"bin": "claude", "permission_mode": "acceptEdits",
             "allowed_tools": ["Bash(git add:*)", "Bash(git commit:*)", "Bash(git status:*)",
                               "Bash(git diff:*)", "Bash(git log:*)"],
             "setting_sources": "user",
             "model": null, "extra_args": []},
  "codex":  {"bin": "codex",  "sandbox": "workspace-write", "network_domains": [], "model": null, "extra_args": []}
}
```

顶层的标量项可以直接用命令改（带类型校验，原子写入，文件权限 0600）：

```sh
timetrace config list                               # 所有可设置的项及当前生效值
timetrace config get upload_output_tail
timetrace config set upload_output_tail false       # 布尔：true/false、on/off、1/0、yes/no
timetrace config set interval_sec 60
```

工具路径也可以用命令设置：`timetrace config set claude.bin /path/to/claude`（`codex.bin` 同理），之后运行 `timetrace agent install`。
其余嵌套项（`claude`、`codex` 的其他字段）和列表（`allowed_repos`）请直接编辑 `config.json`。改完后重启 Runner 才会生效。

| 项 | 缺省 | 说明 |
| --- | --- | --- |
| `cloud_base_url` | TimeTrace 云 | Valley API 地址；必须是 https（仅 localhost 允许 http） |
| `upload_output_tail` | `true` | 任务结束时是否上传（脱敏后的）日志末尾 8000 字节（检查的输出末尾同样受它控制） |
| `max_parallel_per_tool` | `{"claude": 2, "codex": 2}` | 每个工具同时运行的 AI 作业数（1–8）；`timetrace config set max_parallel_per_tool.codex 3` |
| `max_parallel` | `0` | 整台电脑同时运行的作业总数上限（1–8）；0 = 各工具之和 |
| `check_env_drop` / `check_env_keep` | `[]` / `[]` | 检查命令环境里额外去掉 / 保留（名字像密钥的）变量 |
| `interval_sec` | `30` | 本地队列守护进程的空闲轮询间隔 |
| `jitter_sec` / `default_block_sleep_sec` | `300` / `3600` | 撞限额后的唤醒抖动 / 拿不到重置时间时的默认睡眠 |
| `circuit_breaker_failures` / `circuit_window_mins` | `3` / `300` | 熔断：窗口内失败次数上限 |
| `hook_max_tasks` | `5` | on_success 钩子一次最多生成的任务数 |
| `claude.setting_sources` | `"user"` | 无人值守运行加载哪些 Claude 设置；缺省不加载 worktree 里的项目设置 |

- `allowed_repos` 非空时，`timetrace add --repo` 必须落在其中某个目录之下。
- `permission_mode` 决定 Claude 无头运行时能做什么。`acceptEdits` 允许改文件，命令只放行 `allowed_tools` 里的（缺省是本地 git 提交相关的几条）；要让它跑构建和测试，往 `allowed_tools` 加规则（如 `"Bash(npm test:*)"`）或把模式改成 `bypassPermissions`。这是你的决定，工具不替你做。
- Codex 的 `sandbox` 对应 `codex exec -s`（续接时以 `-c sandbox_mode=…` 传入，续接不会退回到 `~/.codex/config.toml` 里更宽的模式）；`workspace-write` 只允许写 worktree 和提交所需的 git 元数据，且关闭网络。
- Codex 的 `network_domains`（默认 `[]`，即断网）列出任务命令可访问的域名，例如 `["*.apple.com"]`，其他域名一律被拦；写法不合规（`*`、`*.com`、地址、URL）时整张清单作废，继续断网。文件夹任务和对话不受影响，始终断网。Codex 没有逐条命令审批：清单里的域名，这台电脑上任何 Codex 任务都能访问，**不要列 Git 服务器**，详见 `docs/SECURITY_REVIEW.md`。

## 自托管

`cloud_base_url` 可配置，缺省指向 TimeTrace 云（`https://apis.atlaspaces.com/timetrace/api/v1`）。服务端（Valley 的 `timetrace` 模块）不在本仓库中；如果你运行自己的兼容服务端：

```sh
timetrace config set cloud_base_url https://valley.example.com/timetrace/api/v1
timetrace cloud login     # 重新绑定到新的服务端
```

客户端只接受 https（本机测试服务器可用 `http://127.0.0.1` / `http://localhost`），不跟随重定向，响应体上限 1 MiB。iOS App 需要指向同一个服务端。

## 安全约束

- 每个任务在独立的 git worktree（`~/.timetrace/worktrees/<id>`，分支 `timetrace/<id>`）里运行，从不碰主工作区。
- worktree 内所有远端的 pushurl 被改成 `no_push://blocked`，`git push` 立即失败；Claude 另加 `--disallowedTools "Bash(git push*)"`，Codex 沙箱内无网络；两个工具的提示词都写明禁止 push、禁止改远端分支和 CI 配置（提示词只是提醒，真正的约束是权限模式和沙箱）。
- Runner 在 worktree 里执行自己的 git 命令之前，会核对 `.git` 指针、`commondir` 和 `config.worktree` 仍是它创建时的样子，被改动就停下等人处理；这些 git 调用还会关闭 fsmonitor、hooks 和外部 diff。
- 远程任务的提示词和追加指令通过 stream-json 标准输入交给 Claude，不进入命令行参数；本机任务和只读对话仍作为位置参数传入（以 `-` 开头也不会被当成选项）。Claude 的权限请求先过本机规则，被规则拒绝的操作手机也无法批准；Claude 只加载用户级设置，不加载 worktree 里的 `.claude/settings.json`。
- 启动工具进程时，名字里含 TOKEN / SECRET / PASSWORD / API_KEY / ACCESS_KEY / CREDENTIAL 的环境变量一律剔除。
- 熔断：默认 5 小时内 3 次失败就停止派工，直到窗口过去或你 `timetrace retry`。
- v0.3 的 on_success 钩子只产出一份声明式 JSON 到 `~/.timetrace/inbox/`，由守护进程下一轮校验后入库；钩子生成的任务不能再生成任务。

## 零付费核验（派发门禁的计费项）

Runner 只在「运行任务不可能产生新增费用」时才派发。这不是配置项，而是每次派发前的实测：

| 工具 | 通过条件 | 实现 |
| --- | --- | --- |
| Claude Code | `claude auth status` 报告 `loggedIn=true`、`authMethod=claude.ai`、`apiProvider=firstParty` 且有 `subscriptionType` | `timetrace/billing.py: verify_claude` |
| Codex | `codex login status` 报告 `Logged in using ChatGPT`，且 `~/.codex/auth.json` 没有写明别的 `auth_mode`、无 `OPENAI_API_KEY`，且 `config.toml` 没有把请求改到别处 | `timetrace/billing.py: verify_codex` |
| Gemini CLI（ACP） | 永不通过（`gemini_billing_unverifiable`），待真实安装审计 | `timetrace/adapters/gemini.py` |
| Cursor（ACP） | 永不通过（`cursor_billing_unverifiable`） | `timetrace/adapters/cursor.py` |

另外两条对两个工具都生效：

- 环境里不能有 API key 或替代端点（`ANTHROPIC_API_KEY`、`ANTHROPIC_AUTH_TOKEN`、`ANTHROPIC_BASE_URL`、`CLAUDE_CODE_USE_BEDROCK/VERTEX/FOUNDRY`、`OPENAI_API_KEY`、`CODEX_API_KEY`、`OPENAI_BASE_URL`），
  Claude 的 `settings.json` 里不能有 `apiKeyHelper` 或上述 `env`。
  Codex 的 `config.toml`（`$CODEX_HOME`、`/etc/codex`，以及 `-p` 指定的配置）里不能用 `openai_base_url`、`chatgpt_base_url` 或 `model_provider`
  把请求改到 OpenAI 以外（例如 magpie 这类本机网关），`codex.extra_args` 里也不能；这时 `codex login status` 仍会显示已用 ChatGPT 登录。
  只定义而没有选用的 `[model_providers.x]` 不受影响，但在别的 provider 上开始的会话不能续接（由 Codex 自己拒绝，已用下述版本实测：codex-cli 0.171.0、0.172.0 和 0.180.0-alpha.5.1）。
  公司通过 macOS 设备管理下发的 Codex 设置不在核验范围内。
- 无论核验结果如何，启动工具进程时这些变量都会从子进程环境中剔除，订阅工具不会经由它们切到按量计费。

核验通过时 adapter 的 `can_enforce_zero_spend` 为 true；否则为 false 并带机器可读原因
（`not_logged_in`、`auth_method_not_subscription:<x>`、`api_key_fallback_in_env:<VAR>` 等），
统一门禁返回 `billing_unverified`，该工具不会收到任务。结论缓存 5 分钟，但真正 spawn 前会强制重新核验。
`timetrace agent doctor` 会逐工具打印核验结论。核验只读登录状态，不会启动模型、不消耗额度。

诊断会区分「未登录或登录已失效」「计费方式不符」和「无法核验」，保留原始原因码。
明确未登录或认证方式不是订阅时，在这台 Mac 上运行 `claude auth login`（Claude.ai 订阅）或
`codex login`（ChatGPT 订阅）；doctor 会使用实际找到的 CLI 路径打印命令。
API key、替代端点、第三方 provider 或配置问题需要按提示手动排查，重新登录不保证消除这些计费路径。
状态命令失败、输出无法识别或套餐未知时不能断定登录过期；先运行 `claude auth status` / `codex login status`
查看具体结果，再决定是否重新登录。修复后运行对应的状态命令和 `timetrace agent doctor`，确认零付费核验通过，
再运行 `timetrace agent sync` 刷新后台 Runner 并上报工具清单。登录恢复后仍需满足额度、接活状态等其他派活条件。
这些提示不会自动登录或修改工具配置。

## 限额消耗的两部分覆盖：终端 + 软件

限额是账号级的，不管你在终端里跑还是在软件里点，烧的都是同一个窗口。timetrace 的到期判断和续接时机必须两边都看得到：

| 消耗来源 | Codex | Claude Code |
|---|---|---|
| 终端（timetrace 无头运行） | `codex exec` 结束后立刻 `account/rateLimits/read` | 每次 `claude -p` 的 `rate_limit_event` |
| 软件（你自己在 Codex 应用 / Claude Code 里用） | 同一接口，服务端真值，天然包含应用内消耗 | **`timetrace statusline`**：挂进 Claude Code 状态栏，每次刷新把 `rate_limits` 写进库 |

关闭 Claude 的主动余量查询和状态栏采集：

```bash
timetrace config set claude.quota_probe false
timetrace statusline --uninstall
```

在当前任务结束后重启 Runner（`timetrace agent install`）。设置为 `false` 时，安装和升级会跳过 TimeTrace 的状态栏钩子，已经加载的钩子调用也会跳过采集。要恢复采集，将设置改回 `true`，再重启 Runner 并安装钩子。未设置时沿用默认的 `true`。

`timetrace setup`（会问一次「让刻迹读取 Claude 额度（安装状态栏钩子）？」，默认是）和 `timetrace agent install`（加 `--no-statusline` 跳过）
在找到 `claude` 时会自动安装 Claude Code 状态栏钩子：往 `~/.claude/settings.json` 写入
`statusLine = "<timetrace 的绝对路径> statusline"`。也可以手动：

```sh
timetrace statusline --install     # 重复运行不会重复包装
timetrace statusline --uninstall   # 移除；原来有自己的状态栏时原样还原
```

已经有自己的状态栏命令时不会覆盖，而是串联：生成 `~/.timetrace/statusline-chain.sh`，把同一份 stdin JSON 先交给
`timetrace statusline`（记录额度，输出丢弃，失败也不影响）再交给你原来的命令，状态栏显示的仍是你原来的输出。
原来的 `statusLine` 记在 `~/.timetrace/statusline-original.json`，`settings.json` 首次修改前备份为
`settings.json.timetrace-backup`。`timetrace agent doctor` 会显示钩子是否已安装、上次收到额度样本的时间。

之后 Claude Code 的状态栏会显示 `timetrace · 5h 86% · 7d 97% · codex 35% · ⏳ 3h12m`，同时你交互会话里撞到的限流（100%）会让守护进程停止往 Claude 派工，直到 `resets_at` 过去或有新样本。

判断规则：任一桶最新样本 `used == 100%` 且 `resets_at` 还没到 → 该工具耗尽；`resets_at` 已过而没有新样本 → 视为已重置，照常派工，由真实运行结果说话。

## 两个工具的差别

| | Claude Code | Codex |
|---|---|---|
| 限额读取 | 无按需接口；每次运行的 `rate_limit_event` 顺带给出 | `codex app-server` 的 `account/rateLimits/read`，随时读、不耗额度 |
| 执行 | `claude -p --output-format stream-json --session-id <uuid>` | `codex exec --json -s workspace-write -C <worktree>` |
| 续接 | `claude -p --resume <session_id>` | `codex exec resume <thread_id>` |
| 撞限流 | `rate_limit_info.status == rejected` 或 HTTP 429 | JSONL `error` 事件含 "usage limit"，退出码 1；重置时间取自 app-server |

## Gemini CLI 与 Cursor：通过 ACP 运行，但永不派发

Runner 可以用 Agent Client Protocol（ACP：JSON-RPC 2.0，经标准输入输出逐行传递）驱动 Gemini CLI 和 Cursor。两者共用一个只依赖 Python 标准库的客户端（`timetrace/acp_client.py`），启动命令沿用 Codeg 项目的固定写法：Gemini CLI（≥0.60）为 `gemini --acp --skip-trust`，Cursor 为 `cursor-agent acp`。

在 `~/.timetrace/config.json` 写入配置段即可登记，例如 `"gemini": {"bin": "gemini"}`、`"cursor": {"bin": "cursor-agent"}`（可选 `extra_args`、`timeout_seconds`，缺省 3600 秒）；`timetrace agent doctor` 会显示找到的路径、启动命令和核验结论。两者的 ACP 运行在技术上可用，但 **TimeTrace 从不给 Gemini 或 Cursor 派发任务**：两个适配器的核验结论固定为未通过（`gemini_billing_unverifiable`、`cursor_billing_unverifiable`），门禁在任何配置下都返回 `billing_unverified`，启动和续接一样。没有配置项或构造参数能改变这一点。原因是无法核验零付费和凭据隔离：

- **Cursor**：套餐可能按用量计费，CLI 没有可在派发前核验的信号。
- **Gemini**：经过四轮审查，每一轮都发现 CLI 会自行加载并执行、或可能改变计费的东西。以后若要开放，需要在真实安装上审计并覆盖这些点：
  - 会执行的配置：工作区和上级目录的 `.gemini`（设置里的 MCP 服务器在启动时就运行，不先请求权限）、`.agents`、`.env`；用户的 `~/.gemini/settings.json` 中除登录和计费外的所有键（`mcpServers`、`tools`、`hooks`、`extensions` 等），以及 `~/.gemini` 下的 `extensions`、`commands`、`skills`、`policies`、`agents`；系统级 `/Library/Application Support/GeminiCli`（含 system-defaults 与 policies）；
  - 计费：`security.auth.selectedType` 必须是个人登录，`billing.overageStrategy` 默认 `ask`，未能从源码证明 ACP 下不会动用付费 AI 点数；
  - 凭据类型：`~/.gemini/oauth_creds.json` 中非 `authorized_user` 的类型走服务账号等 ADC 路径；
  - MCP OAuth 令牌缓存：`~/.gemini/mcp-oauth-tokens.json` 按 MCP 服务器名（包括 `timetrace`）读取缓存令牌，并可能向缓存里的第三方 tokenUrl 刷新；
  - PATH 与 `node` 解析、版本：`#!/usr/bin/env node` 脚本会按 PATH 找 `node`，版本要固定到审计过的那一版，且不能靠运行 `gemini --version` 获取（它会先加载设置、迁移并清理目录）。

保留下来的通用加固对两者都生效：每次运行只取一次环境快照，子进程只拿到其中的 `PATH`（只保留绝对路径项）、`HOME`、`USER`、`LOGNAME`、`SHELL`、`LANG`、`LC_*`、`TERM`、`TMPDIR`、`TZ`；程序按这份 PATH 解析一次，并以其绝对真实路径启动；令牌只放在发给智能体的 `session/new`、`session/resume`、`session/load` 请求中 MCP 服务器条目的请求头里，不进命令行参数、环境变量和日志；智能体返回的会话 ID 必须是保守的格式且不含令牌，否则不保留。客户端从不调用 ACP 的 `authenticate`。

- **权限**：客户端声明不提供文件系统和终端能力，智能体调用 `fs/*`、`terminal/*` 或其他未知方法一律回 `-32601`。权限请求先过本机规则，再按需问手机，只回答一次性选项（`allow_once` / `reject_once`），从不选「始终允许 / 始终拒绝」；没有手机审批通道（如本地队列）时一律拒绝，切换模式的请求直接拒绝。
- **日志**：可读的对话记录（请求、工具调用、计划、权限决定、智能体文本），每路输出各自缓冲、整段脱敏后才写入；向智能体写入经独立线程，智能体不读输入也不会卡住超时、取消和清理。续接优先 `session/resume`，其次 `session/load`（回放的历史不计入本轮）；都不支持时续接直接失败，不会悄悄开新会话。
- **验证范围**：协议行为只用测试里的模拟智能体（`tests/fake_acp_agent.py`）验证过，这台电脑没有用真实的 Gemini CLI 或 Cursor 跑过上述启动命令。

## 开发

```sh
cd cli && python3 -m unittest discover -s tests -v
```

## Report occurrence timestamps

Runner phase events include an `observed_at` UTC RFC 3339 timestamp captured
at the actual adapter start/resume call and its return/exception boundary.
Preflight renewal, running-event transport, quota upload and checkpoint/git IO
do not define the execution interval. The worker captures times; the owning
thread durably enqueues running without a blocking flush, then flushes events
in sequence after terminal handling. Claim/Plan identity is durable before any
execution; event payloads are durable before any send. Lease heartbeats and
spawn/cancellation fences remain active while the adapter runs. A killed or
lease-fenced attempt without a trustworthy terminal remains unknown.
Outbox retries, including after restart, retain the
original timestamp and event sequence. The server separately records receipt
time, validates observation order and lease/clock bounds, and uses occurrence
time for report day slicing. When claim/renew responses include `server_now`,
new observations use that authenticated server timestamp plus monotonic elapsed
time rather than the computer's wall clock. Out-of-order responses and clock
corrections cannot move recorded observations backwards. Older servers retain
local-UTC behaviour, so keep the system clock synchronized for compatibility
and local lease deadlines. This does not extend a lease or rewrite pending
outbox events. Deploy the Valley `server_now` addition before this runner fix;
the existing nullable `observed_at` migration remains required. Legacy outbox
events without this field remain unknown report measurements, not zero-duration
execution. Existing expired-lease reporting restrictions remain in force.

Pending events for each `(job_id, attempt_id, lease_epoch)` are sent together,
ordered by sequence, then acknowledged in one atomic SQLite update. Attempt
groups follow durable enqueue order, not UUID lexical order. A lost response or
failed local acknowledgment retries the whole unchanged batch; a 409 is never
silently discarded. No schema migration is needed for existing outboxes.
See `tests/integration/README.md` for the real Valley/PostgreSQL cancellation
regression, including lost-response recovery and the next job claim.

### Project background inventory

The Runner reports whether each registered workspace is empty, populated, or
unreadable, plus a root README snapshot (README.md, README.markdown, README,
README.txt in that order, ignoring case). Snapshots are limited to 32 KiB of
UTF-8 and descriptions to 500 characters. Local paths and linked files are not
uploaded. Inventory refreshes update the collection timestamp; no AI is invoked.

## 项目分类执行规则（待发布）

本分支支持 Valley 的 `routing_version: 1` 协议。终端清单上报登录账号的完整 SHA-256 指纹与配置中明确指定的 `claude.model` / `codex.model`；不会上传账号凭据。未指定模型时，Web 显示需要配置，不能加入允许列表。

服务端领取结果携带所需账号、模型；执行器在开始、续租和创建进程前核对本地实际登录与模型配置。切换账号、切换模型或 profile 不匹配会阻止运行。旧任务在所属账号未启用新规则时保持兼容。

当前同一供应商在一台电脑上仍使用其默认终端配置；多个账号可分布于已绑定的不同电脑。此分支尚未发布为 Homebrew 版本，不能把当前稳定版的安装成功当作协议已支持。

模型需显式配置，例如 `tta config set claude.model sonnet`。Codex 使用该账号 `model/list` 返回的模型 ID：`tta config set codex.model <模型ID>`。修改后按命令提示重启 Runner，网页刷新「AI 账号与模型」即可看到上报结果。

### P0 acceptance packs (0.5.8rc1 candidate)

Workspace configuration protocol 3 adds `regression`, `markdown_sections` and
`web_flow` contracts. Upgrade the backend to accept config protocol 3 **before**
installing this candidate. The execution protocol stays at 2.

Regression reuses a locally registered check, freezes tracked tests/configuration
and every file outside an explicit repair scope, and pins the executable/checker.
It proves the registered tests only, not test coverage or an OS sandbox. Markdown
checks require real headings and non-placeholder section bodies; factual accuracy
is outside their scope. Web flow uses at most 20 declarative browser actions with
explicit assertions on the exact commit in the trusted preview renderer; static
pages do not require Docker, stateful previews do. No arbitrary remote command,
JavaScript or external URL is accepted as a contract.

`TIMETRACE_WEB_FLOW_LIVE=1 python3 -m unittest tests.test_web_flow_live` runs the
actual Chromium negative/positive fixture. `tests/live_acceptance_packs.py` is
an opt-in loopback Valley harness with real model calls; it records three task
categories and optionally a same-task feedback/re-receipt round. These are
assistant-operated acceptance samples, never independent new-user research.
