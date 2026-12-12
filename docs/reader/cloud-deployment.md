# Linux 云电脑部署

> 合并后 LinuxDo Reader 是同一个应用的阅读端：源码在 `src/daily_checkin/reader/`，
> 命令用 `daily-checkin reader ...`，统一部署以 [deploy/README.md](../../deploy/README.md) 为准。
> 下文保留合并前的独立部署说明，路径已按统一入口调整。

适用方式：其他任务使云电脑就绪时顺便读一轮；主任务可以随时暂停机器。阅读不调用云 API，不申请运行租约，也不要求主任务等待阅读结束。

## 环境与持久目录

- Linux、Python 3.11+、Chrome / Chromium / Edge，以及浏览器需要的系统运行库。
- 以非 root 用户运行浏览器，保留其 sandbox。首次配置需要该用户的云桌面或其他图形会话。
- 专用数据目录放在持久盘，例如 `/data/daily-checkin/reader`，由运行用户独占。首次登录和后续单轮必须使用同一用户、同一数据目录。
- 以下示例假定源码位于 `/opt/daily-checkin`，虚拟环境位于该目录的 `.venv`。systemd 模板默认用户和组为 `linuxdo-reader`；也可按实际云桌面用户调整，所有位置保持一致。

在运行用户可写的源码目录中安装：

```bash
cd /opt/daily-checkin
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
```

浏览器可使用系统安装包。Linux 默认 `chromium`，也可指定 `--browser chrome` / `msedge`。如使用 Playwright 自带 Chromium，在同一运行用户下安装并查询可执行文件：

```bash
.venv/bin/python -m playwright install chromium
.venv/bin/python -c 'from playwright.sync_api import sync_playwright; p = sync_playwright().start(); print(p.chromium.executable_path); p.stop()'
```

将输出的绝对路径传给 `--executable-path`。程序不会自动下载浏览器，也不会自动寻找 Playwright 缓存。系统库缺失时先补齐库；不通过关闭 sandbox 解决启动错误。

## 首次登录和诊断

在云桌面的终端中运行，首次不加 `--headless`：

```bash
/opt/daily-checkin/.venv/bin/daily-checkin reader --data-dir /data/daily-checkin/reader \
  serve --browser chromium
```

在云桌面访问 `http://127.0.0.1:8771`，打开专用浏览器，自行登录，再绑定账号、运行被动诊断并手动阅读一个话题。确认页面识别和观察证据正常后，停止诊断、关闭专用浏览器并退出 `serve`。

工作台仅监听 loopback；不要将 8771 直接开放到公网。`serve` 全程持有 profile 锁，因此启用独立单轮运行前要退出工作台。需要维护登录态时，先停止自动触发，再用同一目录启动工作台。

可以先检查本地状态：

```bash
/opt/daily-checkin/.venv/bin/daily-checkin reader --data-dir /data/daily-checkin/reader status
```

该命令只读保存的状态。`browser_open: false` 不代表其他正在运行的进程中没有浏览器。

## 单轮命令和事件契约

```bash
/opt/daily-checkin/.venv/bin/daily-checkin reader --data-dir /data/daily-checkin/reader run-once \
  --enabled --trigger-id example:ready-20261116-01 \
  --browser chromium --headless --max-run-seconds 300
```

`--enabled` 是显式开关；省略后不创建数据目录、不打开浏览器。未绑定身份、每日预算耗尽、存在访问限制或 profile 正被占用时直接跳过。每轮重新检查登录身份；登录失效、挑战、限流、页面不支持或浏览器意外退出会结束当轮，不自动刷新、换账号或重启浏览器。

`trigger-id` 接受 1–128 位 ASCII 字符，首位为字母或数字，其余允许字母、数字、`_ . : -`。由主控制器为每一次机器就绪事件提供稳定 ID：同一次事件重试必须复用 ID，每次新的恢复必须换 ID；仅用 Linux boot ID 无法区分保留内存的恢复。不要在每次重试时重新生成随机数或当前时间。

获得 profile 锁后，程序先持久登记 ID，再检查身份、预算和限制，所以这些检查跳过或阅读失败也会消耗该 ID。禁用或锁被其他进程占用时不登记 ID；调用方仍应将该事件视为已尝试，不排队重试。不要删除数据库来重试同一事件。

默认边界沿用工作台：最多运行 1200 秒，每累计活跃 600 秒休息 300 秒，每日活跃预算 3600 秒，日期按 Asia/Shanghai。示例将单轮上限缩为 300 秒。可通过 `--daily-budget-seconds`、`--rest-after-seconds`、`--rest-seconds`、`--max-posts`、`--source latest|unread`、重复的 `--category-id` 和 `--dwell-seconds` 设置边界；每轮使用一致的每日预算设置。

运行结果按行输出 JSON，只包含状态、固定原因码和新 run ID。已完成旧 run 不会被误认为本轮结果。

| 结果 | 常见原因 | 退出码 |
| --- | --- | --- |
| `completed` | `deadline`、`daily_budget`、`post_budget`、`queue_empty` | 0 |
| `skipped` | `disabled`、`duplicate_trigger`、`profile_locked`、`identity_unknown`、`daily_budget`、`cooldown_active` | 0 |
| `failed` | `needs_login`、`identity_mismatch`、`browser_missing`、`reading_uncertain` 等 | 2 |
| 中断 | `interrupted`；等待浏览器、数据库和锁清理 | SIGINT 为 130，SIGTERM 为 143 |

硬关机无法执行清理。下次获得锁后，旧活跃任务标为中断；程序仅回收能够确认已失效的自有浏览器标记。遇到 `manual_close_required` 时检查该用户的专用浏览器进程，不删除身份、预算或访问限制来绕过状态。

## 触发方式：二选一

### 由已有的机器就绪事件触发（推荐）

主控制器确认云电脑 ready 后，在云内异步启动上面的 `run-once`。它只负责发起，不等待阅读结束、不将阅读加入主任务的 busy / hold / 暂停条件。触发失败也不影响主任务。

有 systemd 和对应权限时可使用临时单元脱离远程终端，例如由云内的主任务启动脚本执行：

```bash
# 由控制器注入本次事件的稳定 ID；同一事件重试沿用这个值。
# LINUXDO_ACTIVATION_ID 必须已设置，且符合上述字符和长度约束。
if [ -n "${LINUXDO_ACTIVATION_ID:-}" ]; then
  systemd-run --no-block --collect --unit=linuxdo-reader-once \
    --property=User=linuxdo-reader --property=Group=linuxdo-reader \
    --property=Nice=10 --property=IOSchedulingClass=idle \
    --property=KillMode=control-group --property=TimeoutStopSec=30 \
    /opt/daily-checkin/.venv/bin/daily-checkin reader --data-dir /data/daily-checkin/reader \
    run-once --enabled --trigger-id "$LINUXDO_ACTIVATION_ID" \
    --browser chromium --headless --max-run-seconds 300 || :
fi
```

固定单元名使上一轮仍在运行时的新触发立即失败；该失败是可跳过的附属动作。示例在未提供 ID 时跳过，并用 `|| :` 保证触发失败不因主脚本的 `set -e` 中止主任务；错误仍会打印到日志。主控制器不应推迟暂停。没有 systemd 时，由现有进程管理器提供同等的异步启动和进程清理。

本仓库提供了命令和事件契约；外部控制器的实际接线与云端安装需要在其部署中完成。

### 云内观察器（尽力检测）

没有现成的就绪事件时，可安装 [systemd 模板](../deploy/systemd/linuxdo-reader-wake.service)。它调用 `watch-wake --enabled`：每次 Linux boot 尝试一次，以后每隔 30 秒采样墙钟，间隔达到 120 秒时尝试新的一轮。阅读在独立异步任务中运行，其正常用时不会被当成机器恢复；阅读仍活跃时遇到恢复只跳过，不排队。

同一数据目录只允许一个观察器；它用独立的 `wake.lock`，不长期占用浏览器 profile。boot ID 去重可防服务在同次启动中反复运行；恢复事件仅在当前观察进程中检测。

采样不是平台恢复通知：小于阈值的暂停、观察器停运期间的恢复可能漏掉，墙钟跳变或进程卡顿可能误判。需要覆盖每次恢复时，接入上面的明确就绪事件。不要同时启用两种方式，否则它们使用不同事件 ID，可能顺序运行两轮。

安装前先按实际用户、源码目录和浏览器路径编辑模板。然后安装并启用：

```bash
sudo install -m 0644 deploy/systemd/linuxdo-reader-wake.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now linuxdo-reader-wake.service
journalctl -u linuxdo-reader-wake.service -n 50 --no-pager
```

服务不会主动恢复云实例、发保活请求或持有云活动租约。开机启用时会尝试一轮；需要维护时用 `sudo systemctl stop linuxdo-reader-wake.service`。停服务会取消尚在运行的阅读并等待有限清理，云平台仍可随时暂停整台机器。

## 验证

先在目标 Linux 的同一用户和浏览器环境运行 localhost 集成测试。显式指定浏览器可以避免缺失安装被自动跳过：

```bash
LINUXDO_TEST_BROWSER=chromium .venv/bin/python -m pytest -q tests/test_browser_local.py
```

使用自带 Chromium 时改为 `LINUXDO_TEST_BROWSER_EXECUTABLE=/绝对路径`。通过本地测试后，再进行云端登录、短时阅读和断开个人电脑的验收，确认原生页面可见性、站点响应和数据落盘。

验收必须从实际 systemd / 主任务服务环境重新使用已经登录的 profile。部分 Chromium 安装依赖桌面 D-Bus 或密钥环解密 Cookie，仅同一用户、同一目录不保证系统服务能复用登录态；需要让服务使用正确且持续可用的图形／密钥环会话环境，并在断开个人电脑后再验证一次。缺失登录态时程序会结束当轮，等待人工处理。

真实阅读计数必须另行观察；localhost 测试不建立 Linux.do 账号层面的兼容或计数结论。
