# 云电脑与 VPS 部署（可选）

目标：VPS 每天开机 → 云电脑开机 3 分钟后自己跑一次雨云签到 → 时间窗结束关机。
本目录只放定时与开关机脚本；不改变程序的默认行为，也不把凭据写进任何文件。

## 1. 云电脑（Linux 桌面 + Chrome）

```bash
git clone <本仓库> ~/daily-checkin
cd ~/daily-checkin
python3 -m venv .venv && . .venv/bin/activate
pip install -e ".[selenium]"        # selenium 只给下面的 ChromeDriver 通道用
sudo apt install -y chromium chromium-driver xvfb   # chromium 与 chromium-driver 版本必须一致
python3 -m playwright install --with-deps chromium   # 用系统 Chrome 时可省略
python3 -m daily_checkin --data-dir ~/.local/share/daily-checkin init
python3 -m daily_checkin --data-dir ~/.local/share/daily-checkin login rainyun   # 手动登录一次并绑定身份
```

`login rainyun` 会开有头窗口：先尝试环境变量里的账号密码；遇到腾讯点选验证码时，装了
`pip install -e ".[slider]"`（`ddddocr` + `opencv-python`）会自动识别点击，没装或识别失败
就等你手动完成（`DAILY_CHECKIN_RAINYUN_SLIDER=0` 可强制关闭求解器）。

已有数据库升级上来时，雨云不会自动出现：**先跑一次 `init`**（只合并内置站点，不会覆盖绑定或设置），
再用 `list` 确认 `rainyun` 已收录。

## 2. 凭据文件（mode 600，不进仓库）

```bash
mkdir -p ~/.config/daily-checkin && chmod 700 ~/.config/daily-checkin
printf '%s\n' \
  'DAILY_CHECKIN_RAINYUN_API_KEY=你的APIKey' \
  'DAILY_CHECKIN_RAINYUN_ACCOUNT=你的账号' \
  'DAILY_CHECKIN_RAINYUN_PASSWORD=你的密码' \
  'DAILY_CHECKIN_RAINYUN_BROWSER=selenium' \
  > ~/.config/daily-checkin/rainyun.env
chmod 600 ~/.config/daily-checkin/rainyun.env
```

只填 API Key 也能签到（身份绑定 + 积分续费需要它）；账号密码只影响会话过期后能否自动重登。
程序绝不把这些写入数据库、界面、日志或任务参数。

`DAILY_CHECKIN_RAINYUN_BROWSER=selenium` 打开 ChromeDriver 通道（见第 6 节）；删掉这一行就回到
Playwright 通道，两者共用同一个浏览器 profile，登录态互通。

## 3. 定时（user 级 systemd，不 sudo）

```bash
mkdir -p ~/.config/systemd/user
cp ~/daily-checkin/deploy/systemd/daily-checkin.* ~/.config/systemd/user/
systemctl --user daemon-reload
systemctl --user enable --now daily-checkin.timer
systemctl --user list-timers daily-checkin.timer
journalctl --user -u daily-checkin.service -n 50
```

- `OnBootSec=3min`：开机即跑，正好对上 VPS 的开机时间窗。
- `OnCalendar=*-*-* 10:05`：即使机器一直开着也每天跑一次。
- 需要保持用户登录态：`loginctl enable-linger $USER` 只在你希望注销后仍运行时才用；
  有头浏览器在无桌面会话时更容易被人机验证卡住，此时把 `DAILY_CHECKIN_BROWSER_HEADLESS` 设为 `1`。

手动试跑：

```bash
sh ~/daily-checkin/scripts/cloud-run.sh checkin
```

## 4. 界面仍然只在 127.0.0.1

云电脑上 `serve` 依旧只绑 `127.0.0.1:8769`。要看界面请开 SSH 隧道，不要做反向代理：

```bash
ssh -L 8769:127.0.0.1:8769 用户@云电脑
```

## 5. VPS：只负责开机/关机

```bash
cp deploy/vps/cron.example 里的两行到 crontab -e
```

- `start --wait` 调 `POST /product/rcs/{id}/start` 并轮询到 running；
- `stop --if-we-started-it` 只关**今天由这个脚本开起来**的机器（状态文件
  `~/.local/state/daily-checkin/power.json`，`chmod 600`），你手动开的机器不会被误关；
- API Key 由 `--env-file`（默认 `~/.config/daily-checkin/rainyun.env`）提供，cron 里不出现密钥；
- 退出码：0 正常/无需操作，2 API 或参数错误，3 等待超时。

## 6. 云电脑上确认到的情况

在 `leshao1` 上用真账号核对过、已经对齐的部分：

- 登录表单字段与登录 POST 的实际路径（`https://api.v2.rainyun.com/user/login`）；
- `/user/` 里的身份（`data.ID`）与积分余额（`data.Points`，每次签到 +500）；
- 领取成功后徽章变成「已完成」、弹窗标题变成「今日已签到」，所以页面自己会留痕；
- `GET /product/id_list` 返回空对象时按 0 台实例处理；
- `button.daily-check-in-task`、`.daily-check-in__title`、`.daily-check-in__status`
  三个选择器与真机文案一致。

### Cap 人机验证：两条通道

签到按钮后面是 Cap 的 PoW 组件（`cap-widget`）。它会不会放行，取决于浏览器怎么被驱动：

| 通道 | 结果 |
| --- | --- |
| 默认 Playwright | 组件在控制台打出 `[instr_blocked] Instrumentation blocked (automated_browser)`，随后自己取消 `POST https://cap.rainyun.cn/<key>/redeem`；一轮约 10 秒返回 `needs_verification` |
| `DAILY_CHECKIN_RAINYUN_BROWSER=selenium` | 能领到：2026-12-11 实测积分 4000 → 4500 |

ChromeDriver 通道照搬参考实现（LMTXQ/Rainyun-QingLong, MIT）的 clean 模式，并且只有三件事是决定性的：

- 去掉 ChromeDriver 自己注入的东西（`--enable-automation` 开关、`cdc_*` 全局变量），
  所以浏览器不再自称“有驱动在控制”。不注入任何指纹脚本，也不改 UA；
- 窗口要装得下屏幕：`1280x900` 的窗口放在 822x600 的桌面里，组件能算完，
  但服务端回 403 `invalid_solution`。当前桌面不够大时代码会自己起一个
  1920x1080 的 Xvfb（`:99` 起找空闲号），用完就关；
- `cdc_*` 的清理必须跑在页面脚本之前，所以走
  `Page.addScriptToEvaluateOnNewDocument` 注入。

它不做的：不伪造指纹、不摘 CDP。验证码不在这条通道里解——由可选的 `slider`
求解器（`rainyun_slider`，参考实现的 ddddocr + OpenCV 点选识别）在登录时处理；
站点若再收紧（比如又出现 `instr_blocked`），这条通道会退回和 Playwright 一样的行为——报
`needs_verification`，由人在 `DISPLAY=:1` 的浏览器里点一次。真遇到就把
控制台那行原文记进本节，再回来看 `rainyun_cap.py`。

`login rainyun` 仍然走 Playwright（没装 `slider` 求解器时点选验证码要人看着），两条通道共用
`<数据目录>/browser-profile`，所以登录态互通。

### 2026-12-15 站点更新后的无桌面 VPS 部署要点（华为云 Ubuntu 24.04 实测）

雨云控制台 2026-12-15 的前端更新改了四个行为，全部在一台无桌面 VPS 上实测：

- **`domcontentloaded` 永不触发**：rainyun 家族导航改到 `commit` 就返回，由页面的
  封闭动作自己轮询就绪状态；
- **SPA 依赖自己的 Service Worker 才渲染**：rainyun 会话以 `service_workers="allow"`
  启动（其它家族仍 `block`），并且不能装上下文级路由守卫——一个只放行的
  `context.route` 就足以卡死 SW 注册、页面永远空白；
- **签到组件拒绝 headless**：headless 下壳能挂载但徽章/弹窗不渲染，读到的永远是
  未登录假象。无桌面服务器必须 `DAILY_CHECKIN_BROWSER_HEADLESS=0` + Xvfb
  （例如 `:99` 1440x900）跑**有头**浏览器；
- **静态 chunk 可能被对端限速**（实测 2.4MB 的 chunk-vendors 只有 ~10KB/s）：
  状态读取是两段式的——先最多 240s 等 `#app` 壳挂载，壳出现后再 15s 判定徽章；
  去掉路由守卫后 Chromium 的 HTTP 缓存能把 chunk 缓住，预热一次后续秒开。
  首次部署后手动跑一轮让缓存热起来，别把首跑的 `needs_login` 当成配置错误。

续费通道（雨云不向 API Key 开放扣分接口，错误码为「该接口未对 API Key 开放」）：
`run --renew` 自动优先用已登录网页会话（页面内 fetch + 站点自己的 CSRF 令牌
`GET /user/csrf` → `X-CSRF-Token`，失败码 10012 自动刷新重试），报告里的
`channel` 字段标明 `web`/`api`；`renew --web` 显式走网页通道。签到点击在
ChromeDriver 通道上时，续费会话仍用 Playwright（`BrowserFactory.api_session`）。
chromedriver 与浏览器大版本必须一致（本例 160.0.8195.19，
`https://storage.googleapis.com/chrome-for-testing-public/<版本>/linux64/`）。

## 7. 阅读工作台（可选）

同一个仓库、同一个虚拟环境已经包含阅读端。阅读数据默认放在
`~/.local/share/daily-checkin/reader`；云端建议显式指定持久盘目录。

首次仍需在云桌面里人工完成登录、绑定和页面诊断：

```bash
DISPLAY=:1 ~/daily-checkin/.venv/bin/daily-checkin reader \
  --data-dir /data/daily-checkin/reader serve --browser chromium
# 浏览器访问 http://127.0.0.1:8771；完成后停止 serve，再启用自动任务
```

也可以直接使用统一工作台 `daily-checkin serve`，阅读页在 `/reader/`（同一 8769 端口）。

让签到任务结束后顺带触发一轮阅读（异步、可跳过，不延长机器占用）：

```bash
export DAILY_CHECKIN_READER_ENABLED=1
export DAILY_CHECKIN_READER_DATA_DIR=/data/daily-checkin/reader
export DAILY_CHECKIN_READER_BROWSER=chromium
sh ~/daily-checkin/scripts/cloud-run.sh checkin
```

- 主任务结束后用 `systemd-run` 异步启动；触发失败只记日志，不影响签到结果，也不申请 hold。
- 同一 `trigger-id` 重复触发会跳过；上一轮仍在运行则新触发直接失败。每次新的恢复应换 ID。
- 也可显式跑一轮：`daily-checkin reader --data-dir ... run-once --enabled --trigger-id ...`。
- 没有现成就绪事件时，可另装 `deploy/systemd/linuxdo-reader-wake.service`（尽力检测，
  不要和上面的触发方式同时启用）。
- `serve` 持有阅读 profile 锁，期间单轮会以 `profile_locked` 跳过。

systemd user 服务读不到交互 shell 的 `export`，需要 drop-in：

```ini
# ~/.config/systemd/user/daily-checkin.service.d/reader.conf
[Service]
Environment=DAILY_CHECKIN_READER_ENABLED=1
Environment=DAILY_CHECKIN_READER_DATA_DIR=/data/daily-checkin/reader
Environment=DAILY_CHECKIN_READER_BROWSER=chromium
```
