# 云电脑与 VPS 部署（可选）

目标：VPS 每天开机 → 云电脑开机 3 分钟后自己跑一次雨云签到 → 时间窗结束关机。
本目录只放定时与开关机脚本；不改变程序的默认行为，也不把凭据写进任何文件。

## 1. 云电脑（Linux 桌面 + Chrome）

```bash
git clone <本仓库> ~/daily-checkin
cd ~/daily-checkin
python3 -m venv .venv && . .venv/bin/activate
pip install -e .
python3 -m playwright install --with-deps chromium   # 用系统 Chrome 时可省略
python3 -m daily_checkin --data-dir ~/.local/share/daily-checkin init
python3 -m daily_checkin --data-dir ~/.local/share/daily-checkin login rainyun   # 手动登录一次并绑定身份
```

`login rainyun` 会开有头窗口：先尝试环境变量里的账号密码，遇到滑块就等你手动完成。

已有数据库升级上来时，雨云不会自动出现：**先跑一次 `init`**（只合并内置站点，不会覆盖绑定或设置），
再用 `list` 确认 `rainyun` 已收录。

## 2. 凭据文件（mode 600，不进仓库）

```bash
mkdir -p ~/.config/daily-checkin && chmod 700 ~/.config/daily-checkin
printf '%s\n' \
  'DAILY_CHECKIN_RAINYUN_API_KEY=你的APIKey' \
  'DAILY_CHECKIN_RAINYUN_ACCOUNT=你的账号' \
  'DAILY_CHECKIN_RAINYUN_PASSWORD=你的密码' \
  > ~/.config/daily-checkin/rainyun.env
chmod 600 ~/.config/daily-checkin/rainyun.env
```

只填 API Key 也能签到（身份绑定 + 积分续费需要它）；账号密码只影响会话过期后能否自动重登。
程序绝不把这三项写入数据库、界面、日志或任务参数。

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
- `/user/` 里的身份（`data.Id`）与积分余额（`data.Points`，每次签到 +500）；
- 签到页徽章点击后仍停在「去签到」，站点不写已签到的标记，所以成功与否只能由积分余额上涨确认；
- `GET /product/id_list` 返回空对象时按 0 台实例处理。

还差一项，而且**不是本工具能补上的**：

- Cap PoW（`cap-widget`）：控件先在控制台打出
  `[instr_blocked] Instrumentation blocked (automated_browser)`，随后自己取消
  `POST https://cap.rainyun.cn/<id>/redeem`，也就是站点主动拒绝自动化浏览器。
  工具不去绕过它（不加指纹隐藏补丁、不摘 CDP），所以这一步如实报
  `needs_verification`，由人在浏览器里手动点一次签到。
  `button.daily-check-in-task`、`.daily-check-in__title`、`.daily-check-in__status`
  三个选择器已按真机文案对齐。

因此定时器每天会报一次 `needs_verification`（约 10 秒就返回，不会空等），
人工补签一次即可；等站点改了策略再回来调 `_rainyun_cap`。
