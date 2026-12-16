# Daily Checkin · 每日签到

一个本地优先的每日签到工具：**一站一个绑定账户，以站点明确回执确认结果**。
Python + Playwright 专用浏览器 + SQLite，附精简中文界面和可选 Windows 计划任务。
它不做持续保活、注册、多账户养号、密钥分发或跨站资产管理，也不依赖旧版应用运行。

> **全部站点均未真实验收。** 收录、备份中的 healthy、登录成功或 HTTP 200，都不表示签到可用。
> 首次使用需要你在专用浏览器中登录，并逐站核验身份、签到接口、回执日期及重置时区。
> 计划任务默认未安装；开发和离线测试不应使用真实账户、调用真实 solver 或实际签到。

## 1. 安装

需要 Python 3.11+、Windows 当前用户桌面会话。首次安装依赖和 Chromium 需要联网。
以下 PowerShell 命令在项目根目录执行，不修改全局 Python：

```powershell
Set-Location D:\gitcode\daily-checkin
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m playwright install chromium
```

如果使用 uv，可替代前两步安装流程：

```powershell
uv venv --python 3.11
uv pip install --python .venv\Scripts\python.exe -e ".[dev]"
.\.venv\Scripts\python.exe -m playwright install chromium
```

`.venv` 应建在此项目内，Windows 脚本使用这里的 `pythonw.exe`，不依赖当前工作目录或 PATH。
如果公司策略不允许执行 PowerShell 脚本，请按本机策略操作；也可直接使用命令行入口。

## 2. 初始化与安全导入

```powershell
$DataDir = Join-Path $env:LOCALAPPDATA "DailyCheckin"
.\.venv\Scripts\python.exe -m daily_checkin --data-dir $DataDir init
.\.venv\Scripts\python.exe -m daily_checkin --data-dir $DataDir list
```

仓库**仅内置 19 个站点的公开配置**，不带登录会话或账户 UID。`init` 和 `list` 只处理本地数据。
可选导入自己的备份；请传原文件路径，不要把备份复制到仓库：

```powershell
.\.venv\Scripts\python.exe -m daily_checkin --data-dir $DataDir import-backup "D:\path\your-backup.json"
```

- 仅接收 `health.status == "healthy"` 且 `disabled != true` 的记录。
- 保留原 `automaticExecutionEnabled=false`，不会擅自启用被关掉的自动执行。
- 只导入白名单元数据：规范化站点地址、显示名、绑定 UID 和启用标记；不导入 token、cookie、密码、余额、备注或任意自定义 URL。
- 按 origin 合并；已知内置路由优先，已有绑定不允许静默换号。通用导入站点仍需验证兼容性。
- 本次备份统计为 **29 条、22 条符合过滤条件**；与原 17 个站点有 6 个重合，合并后为 **33 个唯一站点**。这只是元数据统计，不是「33 站稳定可用」的验收结论。

实际账户绑定仅存私有数据目录，不写进 README、源码、测试夹具或版本库。
重新运行导入是合并，不是删除已有站点；不应把某条备份记录被跳过理解为已删除本地绑定。

## 3. 启动界面与首次登录

前台启动，适合第一次使用与查看错误：

```powershell
.\.venv\Scripts\python.exe -m daily_checkin --data-dir $DataDir serve
```

手动打开 [http://127.0.0.1:8769](http://127.0.0.1:8769)。服务只绑定本机，不自动打开浏览器、登录或签到。
页面首次加载、搜索、筛选、「刷新列表」只读取本地记录。记录日期可能是上一次运行，不是实时站点状态。

1. 选择站点的登录方式：手动 / LinuxDO / GitHub；再选「登录浏览器」：专用浏览器（默认）或日常浏览器。
2. 点「登录 / 处理」，确认后才会打开浏览器，由你完成登录、OAuth 授权、2FA 和人工验证。
3. 专用浏览器会话保存在专用 `browser-profile`。它不是、也不会复制日常 Chrome 的默认 profile；你可能需要在这里首次登录 LinuxDO / GitHub。
4. 身份接口验证通过才绑定账户。若显示账户不匹配，切回原绑定账户；不要编辑数据库来绕过检查。
5. 先点「查状态」，确认站点和日期行为，再决定是否实际签到。登录成功不代表已签到。

### 日常浏览器登录（可选，需装扩展）

不想在专用浏览器里重复登录 GitHub/LinuxDO 时，把站点的「登录浏览器」切到**日常浏览器**：

1. 首次使用需在你的 Edge/Chrome 中安装「Daily Checkin 登录助手」扩展：打开 `edge://extensions`（Chrome 为 `chrome://extensions`）→ 开发人员模式 → 加载解压缩的扩展 → 选择安装目录下的 `static/browser_helper` 文件夹（源码运行时为 `src/daily_checkin/static/browser_helper`）。详见该文件夹内的使用说明。
2. 发起登录后，工具会打开你的日常浏览器访问一个本机助手页（`http://127.0.0.1:8769/browser-login.html`），扩展用你已有的 GitHub/LinuxDO 登录状态完成授权，回传导调。
3. 换码、身份核验与绑定仍在工具的专用页面完成；扩展不申请 Cookie/历史/密码权限，每次登录一个 360 秒过期的票据。
4. 两种登录浏览器可随时按站点切换，已绑定账户不受影响；日常浏览器方式仅影响登录环节，签到仍走工具专用机制。

也可通过命令行登录；`SITE_ID` 从 `list` 输出读取：

```powershell
.\.venv\Scripts\python.exe -m daily_checkin --data-dir $DataDir login SITE_ID --timeout 300
```

首次绑定由登录流程核验；安全导入的 expected UID 是既有绑定约束，而不是已验证的浏览器会话。
遇到待人工验证、OAuth/2FA 或浏览器流程不兼容，界面会保留待处理状态，不会假装登录成功。

### 查询与执行是两件事

```powershell
# 默认只读：会访问已配置站点核验身份和状态，但不提交签到。
.\.venv\Scripts\python.exe -m daily_checkin --data-dir $DataDir run
.\.venv\Scripts\python.exe -m daily_checkin --data-dir $DataDir run --site SITE_ID

# 显式许可实际签到；先确认身份与当天回执，再判断是否需要提交。
.\.venv\Scripts\python.exe -m daily_checkin --data-dir $DataDir run --site SITE_ID --execute
```

`--site` 可重复提供；不指定时处理已启用站点。每次 `run` 都是有限的一次运行，不是常驻保活。
界面的全局和单站签到都需要确认；「查状态」始终为 `execute:false`。
批量签到不受搜索/筛选影响；UI 会列明实际范围，排除停用、未绑定、已确认和待核对站点。

- `pending` / `uncertain` / `unknown` 是**待核对，不是失败**。先只读查询回执，不能因超时或重启而重复投递。
- `needs_login` / `needs_verification` 需要人工处理；`identity_mismatch` 需要核对账户。
- `rate_limited` 应等待站点或服务要求的时间；`unsupported` 不承诺当前适配可用。
- 奖励只显示明确返回的字段与**原始单位**，不推算余额差、不换算、不做跨站加总；无奖励字段就不虚构数值。
- 使用各站配置时区。初始时区/重置规则尚未逐站确认，界面会提示；不能通过修改本地日期补领已经错过的站点日期。

手动、计划任务、浏览器登录共用跨进程锁；提交前持久化 pending，崩溃后仅核对，不盲目重投。
可重试的提交前错误有次数与冷却限制，但不是无限自动重试。不要通过删库/删除回执解除保护。

### 站点管理与删除

界面顶部「工作台 / 今日总览 / 站点管理」标签切换三个视图。管理视图紧凑列出全部站点（名称、来源、绑定状态、启用开关、删除按钮），支持按名称或域名搜索。
删除**只移除本机数据**（站点设置、本地回执、冷却记录），不会访问该网站，也不会撤销已发出的签到；操作需在确认对话框中明确确认，不可恢复。

- 后台任务（查询/签到/登录）运行期间删除会被拒绝，任务结束后重试。
- 删除全部站点并重启服务，会自动恢复 19 个内置站点；重新运行 `init` 也可恢复内置站点；导入过的站点需重新 `import-backup`。
- 专用浏览器 profile 中的登录会话不随站点删除清除；重新添加同一站点可能沿用旧会话。
- 删除站点不影响已安装的计划任务（任务按当前站点清单执行）。

命令行等价操作：

```powershell
.\.venv\Scripts\python.exe -m daily_checkin --data-dir $DataDir remove SITE_ID
```

未知站点退出码 2；与其他签到/登录进程冲突时退出码 3。

### 雨云 Rainyun（第 18 个内置站点）

雨云没有可调用的签到接口，签到靠点页面按钮，所以它是唯一走**受控页面通道**的站点：
只暴露四个固定动作（打开签到页、读页面状态、点签到、自动登录），选择器与超时都是源码里的常量，
配置、界面和站点记录都无法传入脚本或选择器。

已有本地数据库不会自动多出这一站：升级后运行一次 `init` 即可合并进来（只合并内置站点，不覆盖已有绑定或设置）。

首次配置：

1. 设置 API Key（只用于核对账号身份和积分续费，不参与签到）：`DAILY_CHECKIN_RAINYUN_API_KEY`
2. 可选：设置账号密码，让会话过期后能自动重新登录一次：
   `DAILY_CHECKIN_RAINYUN_ACCOUNT` / `DAILY_CHECKIN_RAINYUN_PASSWORD`
3. 手动登录一次并绑定身份（会开出有头浏览器窗口）：
   `... -m daily_checkin --data-dir $DataDir login rainyun`
4. 之后每天先只读核对，再显式执行：
   `... run --site rainyun` / `... run --site rainyun --execute`

判定规则与其它站点一致，不多不少：

- 页面状态读不到 → `needs_login` / `uncertain`，**绝不在状态未知时点按钮**。
- 点了按钮但页面没有确认 → `uncertain`（可能已生效），之后只核对、不重投。
- 自动登录每个浏览器会话最多一次；遇到腾讯点选验证码时，装了可选求解器
  （`pip install -e ".[slider]"`，即 `ddddocr` + `opencv-python`）就自动识别点击，
  没装、识别不了或被 `DAILY_CHECKIN_RAINYUN_SLIDER=0` 关闭时失败关闭，提示手动登录一次。
- 回执里的奖励是脚本实际领取的「500 积分」选项，不是余额差推算。

### sub2api 站点的账号密码自动登录（k40 等）

sub2api 家族（k40、100xlabs）的会话令牌存在站点自己的 localStorage 里，过期后整个站点变成
`needs_login`。站点把 `登录方式` 选成 `sub2api-auto`（k40 默认即是）并在环境变量里放一对凭据后，
过期时每个浏览器会话会自动重登**一次**：

```powershell
# 站点 id 大写、非字母数字转下划线:k40 -> DAILY_CHECKIN_K40_*
$env:DAILY_CHECKIN_K40_ACCOUNT = "你的邮箱"
$env:DAILY_CHECKIN_K40_PASSWORD = "你的密码"
```

- 登录是一次对站点自己 `POST /api/v1/auth/login` 的请求，凭据只从环境变量读取；
- 返回的令牌只写进站点自己的 localStorage（和它自己的 SPA 存放位置相同），不回传 Python、
  不进数据库、不进日志；
- 登录失败（密码改了、凭据没配）就维持 `needs_login`，和手动登录一样需要人来处理。

### sub2api 每日抽奖（按站点可选）

sub2api 站点自带的每日抽奖也可以自动进行，在站点卡片的「设置」里按站选择：

- `不抽`（默认）：只签到，不抽奖。
- `仅赠送次数`：只抽站点每天赠送的免费次数（bonus）。
- `优先用免费额度`：先抽赠送次数，再用免费额度付费抽（k40 默认）。
- `可用余额`：赠送次数抽完后还允许花真实余额抽，免费额度兜底。

抽奖只在当天签到被站点确认后才进行，两次抽奖之间停顿几秒的随机时长；
消费、中奖与剩余次数全部以站点自己的返回为准，「今日总览」页展示的净得
（中奖减去花费）也直接来自这些回执，不做任何余额推算。抽奖失败不影响
已确认的签到结果，也不会自动重试。

已有本地数据库升级后运行一次 `init`，即可让 k40 拿到这个默认值：补写只在
存储里从未单独设置过抽奖选项时发生，不会覆盖手动改过的设置。

### 今日总览

「今日总览」标签页按**每个站点自己的时区**汇总「今天」，只统计启用站点，
回执以站点确认为准、来自本地数据库：

- 每站一行：签到结果（成功 / 失败 / 未确认）、失败原因、按**原始单位**显示的奖励；
  上一次签到不在今天时，显示「上次 <日期> · 已签到」，不会拿旧回执冒充今天。
- 启用抽奖的站点额外显示当日抽奖小结（次数、免费额度与余额的净得、中断原因）。
- 顶部指标：今日签到成功 / 失败 / 未确认的站点数；签到奖励按单位分列
  （单位不同不相加，如 `+210 quota · +500 points`）；今日抽奖次数与净得。奖励与
  净得只显示明确返回的数值，不推算余额差。

### Altare（第 19 个内置站点）

Altare 控制台的每日奖励页（`/billing/rewards/daily`）每个 **UTC 日**、每个账号只能在一个
**自己拥有（role=owner）的团队**上领取一次。它走已注册的 HTTP 路由，不是页面点击：

- `GET /api/tenants` → 只保留 `role == "owner"` 的团队；没有拥有团队就是 `unsupported`。
- `GET /api/tenants/{tenant}/rewards` → 读 `daily.canClaim`：`true` 为 `due`，全部读到且都为 `false` 才是 `already`。
  某个团队读不到（403/404/500 等）时继续看其它团队，只有一个团队都读不到又不 `due` 时才报它的问题。
- `POST /api/tenants/{tenant}/rewards/claim` → 提交后**必须再读一次状态**，只有 `canClaim` 变 `false` 才算 `success`；
  响应体本身只用来取 `totalRewardCents`，不单独当作回执。

登录：在专用浏览器里手动登录 `console.altare.gg`（邮箱/密码）。令牌只存在于该页面的
`localStorage`（`manhattan_token`），由页面请求通道临时附加，不写入数据库、日志或配置。
奖励按站点返回的 `totalRewardCents` 原样显示，单位 `cents`，不换算成 bolts、不推算余额差。

已有本地数据库升级后运行一次 `init` 合并这一站。`init` 只加配置、不带账户 UID，未绑定时任何
`run` 都直接返回 `needs_login`，所以先登录一次：

1. `... -m daily_checkin --data-dir $DataDir login altare`：在专用浏览器里用邮箱/密码登录；
   站点把这次登录判定为新位置时会向邮箱发验证码，在窗口里输入即可。绑定的是
   `GET /api/user/me` 的 `user.id`，之后长期复用该 profile 的会话。
2. 只读核对：`... run --site altare`
3. 确认是 `due` 后再实际领取：`... run --site altare --execute`

领取归属站点自己的 UTC 当天；如果提交跨过 UTC 午夜，这次结果记为 `uncertain`，不会记到前一天。

### 积分续费（renew）

`renew` 默认只读，只报告将要做什么：

```powershell
# 只读报告
.\.venv\Scripts\python.exe -m daily_checkin --data-dir $DataDir renew
# 显式许可消耗积分
.\.venv\Scripts\python.exe -m daily_checkin --data-dir $DataDir renew --execute
```

默认覆盖全部已知产品类型（rcs/rgs/rcd/rdb/robs/rbal/rpk/rvm/rtt/rap，不限机房），
每次续 7 天、剩余不足 `--threshold-days`（默认 3 天）才触发；`--product-type` 可收窄范围。
某个类型查询失败只跳过并记录原因，不影响其它类型。
按顺序判定并写明原因，任一条命中都**不会扣分**：到期时间读不到、剩余天数高于 `--threshold-days`、
命中 `--blacklist`、该天数没有积分价格、超过 `--max-renewals`。
API Key 只从 `DAILY_CHECKIN_RAINYUN_API_KEY` 读取。

雨云官方不向 API Key 开放续费接口（返回"该接口未对 API Key 开放"），所以真正能扣积分续费的通道是**网页会话**：
工具在已登录的 app.rainyun.com 页面里用页面自己的 Cookie 调同一套接口，POST 自动带上站点自己的
CSRF 令牌（GET `/user/csrf` → `X-CSRF-Token` 头，失败码 10012 时刷新重试一次）。

- `run --renew` 自动优先走网页会话（rainyun 站点存在、启用且会话有效时），不可用时退回 API Key 只读报告；
  报告里的 `channel` 字段标明实际走的通道（`web` / `api`）。
- `renew --web` 显式要求网页通道（会打开专用浏览器）；会话不可用时直接报错退出，不静默降级。

## 4. 验证服务：默认不使用

每站验证服务默认为 `none`。如确需 SolverQ / Pigeon，由你在本机环境变量中手动配置密钥，再在界面明确选择对应服务。
**不会读取附件里的 key，也不会从备份、浏览器或旧程序提取 solver 密钥。**

`.env.example` 只是变量名示例；程序和脚本**不会自动加载 `.env`**：

```text
DAILY_CHECKIN_SOLVERQ_KEY
DAILY_CHECKIN_PIGEON_KEY
DAILY_CHECKIN_SOLVER_DAILY_LIMIT
```

请用你自己的安全方式设置当前进程或当前用户环境变量，不把密钥粘到命令行历史、脚本、仓库或任务参数里。
界面只显示是否配置，不能查看或编辑密钥。进程级环境变量只影响从该进程启动的应用；计划任务需要自己的用户环境，变更后可能需要重新登录 Windows。

每 UTC 日共享创建请求上限默认 20，设为 0 可停用服务请求；各站仍须单独选择服务。
创建请求（含繁忙重试）计入上限，轮询与总等待有界，不会无限烧额度。
外部服务会接收必要的挑战地址/元数据，但不会收到登录 cookie、账户 token 或密码。
Turnstile token 不是签到回执，不等于绕过整页 Cloudflare；首版不自动迁移 `cf_clearance`，也不静默更换同出口代理/UA。

## 5. Windows 无窗口启动与可选定时任务

### 无窗口服务

```powershell
.\scripts\start.ps1 -DataDir $DataDir
```

脚本从自身位置定位项目，用 `.venv\Scripts\pythonw.exe` 隐藏启动，并返回 URL 和新进程 PID。
成功启动或复用已验证的服务后，会打开 `http://127.0.0.1:<端口>/` 工作台；后台 Python 进程仍保持隐藏。
非交互使用或只想取得 URL 时加 `-NoBrowser`，例如 `.\scripts\start.ps1 -DataDir $DataDir -NoBrowser`，即可禁止打开浏览器。
它用 `/health` 加 `/api/session` 的结构验证本服务；仅端口可连通或 HTTP 200 不算通过。
若已有本服务就复用提示，若端口被别的服务占用则退出；不会启动第二个同端口实例或杀已有进程。
复用已有服务不会改变它的 data-dir。必要时可指定 `-Port 8770`，但通常无需运行多个界面服务。

### 明确启用计划任务

**默认未安装，也不会在安装依赖、启动界面或首次登录时自动注册。**
在确认站点可用后，只有你明确运行以下脚本才会安装会执行 `run --execute` 的任务：

```powershell
.\scripts\install-task.ps1 -DataDir $DataDir -DailyAt "10:05"
```

任务名称固定为 `DailyCheckin.Local.Daily`。使用当前用户、Limited 权限、Interactive 会话，不保存 Windows 密码，不提权。
触发器为每天 Windows 本地时间 10:05（可修改）及当前用户登录；`StartWhenAvailable` 在条件满足时补跑，`IgnoreNew` 避免重叠实例。
每天的一次性签到任务在电池供电时也允许运行，拔掉电源不会因此中断任务；不唤醒电脑，也不修改全局电源策略。
没开机时不会运行，之后只能核对仍有效的当天签到，不会追溯已错过的奖励。
安装脚本本身不立即启动任务。你需要保持当前用户已登录；休眠、关机、注销、网络或人工验证可能影响执行。
任务调用相同虚拟环境的 `pythonw.exe`，与 CLI、界面必须使用**同一个 data-dir**，不依赖界面服务常驻。
支持 `-WhatIf` 预览。它不是 Windows 系统服务，也不保证追补已经错过的一整天奖励。

只移除此项目任务：

```powershell
.\scripts\uninstall-task.ps1
```

不会删除其它任务、登录会话、回执或浏览器目录；不会停止已开始的运行。
要暂不参与某站签到，可以在界面取消该站「启用」。选中「启用」只改变参与范围，不会替你安装计划任务。

### 关闭程序

- 前台 `serve`：在启动它的终端按 `Ctrl+C`。
- 隐藏启动：在任务管理器「详细信息」核对启动脚本返回的 PID、可执行文件路径与 `daily_checkin ... serve` 命令行，确认属于此项目后结束该进程。不要结束所有 Python/Chrome 进程。
- 关闭网页只关闭界面，不会停止服务或撤回已发出的签到。停止服务也不等于卸载计划任务。
- 尽量等待当前工作结束再关闭；若中断发生在请求途中，保留 pending 并通过后续只读查询核对。

## 阅读工作台（LinuxDo Reader）

本仓库同时包含原有的 LinuxDo 有限阅读助手，已并为一个应用：同一个 `.venv`、同一个
`daily-checkin` 命令、同一个只绑 `127.0.0.1` 的工作台。

- `daily-checkin serve` 启动统一工作台：签到在 `/`，阅读在 `/reader/`，两页可互相切换。
- `daily-checkin reader ...` 保留阅读端原有子命令：`serve`、`status`、`run-once`、`watch-wake`，
  参数与读取规则不变；`linuxdo-reader` 作为兼容入口仍可单独使用。
- 阅读数据默认放在 `<data-dir>/reader`（数据库 `reader.sqlite3`、专用浏览器 profile、锁）；
  找不到该目录且存在旧的 LinuxDoReader 目录时会沿用它，以保留已登录状态。
- 阅读仍是显式启用、有限时长、可随时中断；不做保活、不自动重试、不伪造阅读。
  真实站点兼容性与阅读计数仍需账号层面验收，详见 [docs/reader/](docs/reader/README.md)。

统一工作台会持有阅读专用 profile 锁直到退出；此时自动阅读单轮会以 `profile_locked` 跳过，
先关闭 `serve` 再执行自动任务。阅读端未启动（锁被占用或 `--no-reader`）时，`/reader/`
返回说明页，签到工作台不受影响。

## 数据与安全边界

Windows 默认目录为 `%LOCALAPPDATA%\DailyCheckin`；POSIX 使用 `$XDG_DATA_HOME/daily-checkin`，未设置时为 `~/.local/share/daily-checkin`。
可用全局参数 `--data-dir PATH` 改位置，必须放在子命令前，且让所有入口保持一致。
运行时数据库、账户绑定、回执、专用浏览器会话与锁都在私有目录，不应放进 Git、公共目录或同步网盘。
本地权限限制不是对已登录本机用户的加密保险箱；不要把此工具开放给不可信用户。

HTTP 仅绑定 `127.0.0.1`，校验 Host、Origin / Fetch Metadata；POST/PATCH 还需要本机会话 CSRF token。
不提供任意目标 URL 执行、凭据编辑、远程访问或遥测。静态资源、字体都从本机提供；页面默认不会访问外部站点。
请勿使用反向代理暴露服务到互联网，也不要为了远程访问关闭这些校验。

**服务器部署仍是可选项，不是默认路径。** 面向云电脑的定时方案在 [deploy/README.md](deploy/README.md)：
user 级 systemd timer 在开机 3 分钟后跑一次签到，VPS 侧的 `deploy/vps/rcs_power.py` 只用雨云 API 开机/关机。
OAuth、2FA、浏览器沙箱、网络出口与长期会话仍需按实际站点逐项验收，界面始终只绑 `127.0.0.1`。

## 离线开发验证

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m compileall -q src
node --check src/daily_checkin/static/app.js
node --check src/daily_checkin/reader/static/app.js
```

UI 的 JavaScript 行为测试使用离线 DOM/fetch 边界，需要 Node.js；没有 Node.js 会跳过该部分，不等于已验收浏览器交互。
自动测试结果与真实账户成功是不同证据。源码中的固定响应、测试回执与 localhost fixture 不代表任何真实站点完成签到。
开发测试不得运行任务安装/卸载脚本，不得用真实账户执行，也不得消耗真实验证服务额度。
# 本机快捷启动

依赖安装完成后，可以双击项目根目录的 `start.cmd`，它会检查已有本地服务，必要时隐藏启动后台，再打开工作台。它不会安装计划任务或触发签到。需要不打开浏览器时，运行 `start.cmd -NoBrowser`。

启动器只为本次 PowerShell 进程使用执行策略参数，不会修改系统的执行策略。`requirements-dev.lock` 记录本次测试使用的依赖版本；需要复现开发环境时，可在虚拟环境内执行 `uv pip install -r requirements-dev.lock -e .`。
