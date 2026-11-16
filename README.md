# LinuxDo Reader · 阅读助手

一个独立的 Windows / Linux 工具：专用浏览器、阅读诊断、有限阅读、断点保存与受限恢复。
Python 3.11+ / Playwright / SQLite / FastAPI，不依赖油猴，也不改动日常浏览器。
Linux 云电脑可显式启用启动／恢复后的单轮阅读，允许随时中断。

**当前是待真实站点验收的首版。** 离线测试通过不代表 Linux.do 已兼容，也不代表阅读一定计入、账号一定保级或不会触发风控。“约 150 个回复后计数停止”的原因尚未在真实账号中复现；程序没有每 150 条重启的策略。

## 安装与启动

以下为 Windows 安装方式，需要 Python 3.11+ 和已安装的 Microsoft Edge。也可显式选择已安装的 Google Chrome。Linux 方式见下节。

在 PowerShell 中执行：

```powershell
Set-Location D:\gitcode\linuxdo-reader
py -3.11 -m venv .venv
.\.venv\Scripts\python.exe -m pip install -e ".[dev]"
.\.venv\Scripts\python.exe -m linuxdo_reader serve
```

也可用 uv 锁定开发环境：

```powershell
uv sync --extra dev --frozen
uv run --frozen linuxdo-reader serve
```

打开 [本地工作台](http://127.0.0.1:8771)。启动服务、打开面板或刷新本地状态都不会启动浏览器、访问 Linux.do 或恢复旧任务。

服务前台运行，按 `Ctrl+C` 退出。可使用 `scripts/start.ps1` 启动；该脚本不安装计划任务，也不自动打开网站。端口被占用时换用 `--port 8772`；服务只接受对应的 `127.0.0.1` 地址，不使用 `localhost` 别名。

```powershell
# 可选 Chrome；仍然使用本工具的独立配置目录
.\.venv\Scripts\python.exe -m linuxdo_reader serve --browser chrome

# 只读本机保存状态，不打开浏览器
.\.venv\Scripts\python.exe -m linuxdo_reader status
```

## Linux 与云电脑

Linux 默认选择系统安装的 Chromium，也支持 `--browser chrome` / `msedge` 或 `--executable-path /绝对路径`。`serve`、`run-once`、`watch-wake` 都支持这些浏览器参数；`--headless` 显式启用无头模式。

首次在云桌面的专用浏览器中完成下面的登录、绑定和诊断，然后退出 `serve`。后续每个启动／恢复事件可运行一轮：

```bash
linuxdo-reader --data-dir /data/linuxdo-reader run-once \
  --enabled --trigger-id example:ready-20261116-01 \
  --browser chromium --headless --max-run-seconds 300
```

`trigger-id` 由调用方为本次启动／恢复提供，相同事件重试沿用同一 ID，新事件使用新 ID。未加 `--enabled` 时直接跳过，不创建数据目录。完成或跳过返回 0，失败返回 2；SIGINT / SIGTERM 等待清理后返回 130 / 143。

推荐由其他任务的机器就绪事件异步触发；没有现成事件时，可以选用 `watch-wake` 和仓库内的 systemd 模板。观察器根据 Linux boot ID 和时钟采样间隔尽力识别恢复，短暂停可能漏掉、时钟跳变可能误判。两种触发方式选一种，阅读不申请保活或阻止主任务暂停机器。

安装、首次配置、事件接入和结果排查见 [云端部署说明](docs/cloud-deployment.md)。

## 首次使用

1. 点击「打开专用浏览器 / 登录」，确认后在新窗口中**自行登录并处理验证**。不导入日常浏览器 Cookie、密码或默认 profile。
2. 点击「确认并绑定当前账号」。绑定使用站点稳定用户 ID；账号不一致会停止，不自动换绑。
3. 点击「运行被动诊断」，在专用浏览器内**手动打开一个话题并正常阅读**。诊断观察页面和上报，不自动滚动、跳帖、查询汇总或重启。
4. 面板显示适配器验证通过后，点击「结束本次」停止诊断。选择阅读边界，再点击「确认边界并开始」。诊断通过只表示当前页面合同可识别，不等于所有站点功能通过验收。
5. 遇到计数停滞、验证、身份变化或异常响应时，先查看原因和证据。不要把一直滚动当作阅读成功。

默认最多运行 20 分钟，累计活跃 10 分钟后休息 5 分钟，每日活跃预算 60 分钟。截止时间包括等待、休息和恢复，日期按 Asia/Shanghai 计算。预算可在面板调整，但不是网站认可的安全阈值。

首版每次读取站点返回的第一页最新／未读列表，最多 100 个话题；分类使用数字 ID 筛选。不进行无界翻页。正文在正常网页中加载，逐步滚动，不直接提交阅读时长。

## 三类证据，不混成“已读”

| 面板信息 | 含义 |
| --- | --- |
| DOM 可见记录 | 页面上观察到的楼层，不代表服务器接收 |
| timing 成功响应 | 对应网页自然发出的请求返回受支持的成功响应，不保证新增统计 |
| 账号汇总／账号级变化 | 账号累计值及有效快照之间的差值，不能归因到某个楼层或本次任务 |

Discourse 上游的阅读上报成功响应可为空正文；账号汇总可能缓存约一小时。重复阅读、汇总暂未变化、蓝点消失都不能单独证明新增阅读量。未知字段显示待确认，不用零代替。

「不确定记录」也包含已观察到未读、正在等候上报证据的楼层；后续确认后会从当前不确定计数中扣除。保存的是实际楼层集合，最高楼层出现不代表中间内容已读。

## 暂停、限流与恢复

- 暂停／休息时移走工具管理的阅读文档到空白页；停止禁止后续动作并确认文档已移走。已经发出的请求与卸载时上报无法撤销。
- 403、登录失效、挑战页和 429 会阻止后续自动操作。存在等待时间时尊重服务器给出的最长有效等待；到期也不自动继续。
- 「重新检查访问限制」是显式的后续检查，不代表清除网站限制；等待尚未到期时不能提前进行。未知等待信息需要人工判断后再检查。
- 限制保存在本地数据库中，重启程序、暂停或更换页面不会清除；旧页面迟到的限流响应也会保留。
- 只有确认**工具拥有的浏览器进程意外退出**时，当前授权任务才最多自动恢复一次。断开连接、蓝点卡住或 150 条计数均不是自动重启依据。
- 手动诊断的刷新、新标签和重启也经过同一限制检查，不会自动开始阅读。工作台重启后旧任务标记为中断，需手动继续；原任务截止时间和恢复额度不会重置。云端 `run-once` 对新触发创建新的一轮，并沿用累计预算和访问限制，不自动恢复浏览器。

**保守续读限制：** 中途重开页面后，如果无法证明整个话题的可见覆盖范围，首版会保留部分／不确定状态，而不是推测全部读完。某些超长话题、过滤话题、站点主题修改或保护机制可能不受支持。

## 数据与隐私

Windows 默认数据目录为 `%LOCALAPPDATA%\LinuxDoReader`；Linux 使用 `$XDG_DATA_HOME/linuxdo-reader`，未设置有效绝对路径时使用 `~/.local/share/linuxdo-reader`。目录包括 SQLite 状态、`browser-profile` 和进程锁。可在子命令前指定 `--data-dir`，云端建议使用持久盘 `/data/linuxdo-reader`。不要与日常浏览器目录共用；工作台和单轮运行使用同一把 profile 锁。

账号绑定和浏览器登录状态仅保存在本机。诊断不存 Cookie、Token、原始请求体／响应体、HAR、帖子正文或任意控制台消息。导出只保留允许的证据字段，默认不含账号 ID；本地话题／楼层编号仍可能反映阅读活动，分享前自行检查。

事件最多保留 14 天／10,000 条；阅读状态、冷却和触发去重记录不因事件清理而删除。备份私有目录前应先停止服务并关闭专用浏览器，不要提交到 Git。程序仅回收能够确认已退出且属于本工具的进程标记；无法核实的标记或仍在运行的进程会要求人工处理，不直接删除数据库或锁来解除保护。

## 开发验证

```powershell
.\.venv\Scripts\python.exe -m pytest -q
.\.venv\Scripts\python.exe -m ruff check .
node --check .\src\linuxdo_reader\static\app.js
.\.venv\Scripts\python.exe -m build
```

默认测试使用临时数据库、模拟驱动和本地 fixture 服务器。浏览器集成测试在新建临时 profile 下运行无头浏览器，Windows 默认 Edge，Linux 默认 Chromium。未配置且未安装时明确跳过；显式设置 `LINUXDO_TEST_BROWSER` 或 `LINUXDO_TEST_BROWSER_EXECUTABLE` 后缺失或启动失败则测试失败。它们不访问 Linux.do。

详细验收记录见 `docs/validation.md`；设计和实现计划位于 `docs/superpowers/`。

使用前请自行确认 [Linux.do 当前服务条款](https://linux.do/tos)。本工具不包含自动点赞、发帖、回帖或验证绕过。云端启动／恢复触发需要显式启用。
