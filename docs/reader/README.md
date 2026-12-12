# LinuxDo Reader · 阅读端

LinuxDo 有限阅读助手，已并入 `daily-checkin` 统一应用：源码在
`src/daily_checkin/reader/`，命令是 `daily-checkin reader ...`，`linuxdo-reader`
保留为兼容入口。安装、部署和安全边界以仓库根目录的 [README](../../README.md) 与
[deploy/README.md](../../deploy/README.md) 为准。

## 入口

- 统一工作台：`daily-checkin serve`，阅读页在 `http://127.0.0.1:8769/reader/`。
- 独立阅读面板：`daily-checkin reader serve --port 8771`（或 `linuxdo-reader serve`）。
- 单轮自动阅读：`daily-checkin reader --data-dir <dir> run-once --enabled --trigger-id <id> ...`。
- 状态：`daily-checkin reader status`；只读本地保存的状态，不打开浏览器。

阅读数据默认在 `<data-dir>/reader`：`reader.sqlite3`、`browser-profile/`、`profile.lock`
和 `wake.lock`。首次登录、绑定身份和诊断必须在同一用户、同一数据目录下完成。

## 边界

- 有限时长、每日活跃预算、休息间隔、帖子上限都可显式配置；停止或中断后不自动继续。
- 不保活、不申请云运行租约、不自动重试；登录失效、挑战、限流或页面不支持时结束当轮。
- 不做自动点赞、发帖、回帖或验证绕过；真实阅读计数不等同于本机测试通过。
- 工作台只绑 `127.0.0.1`，校验 Host、Origin、Fetch Metadata 和本机控制 token；
  不要把端口反向代理到公网。
- `serve` 全程持有专用 profile 锁；自动单轮遇到锁占用会跳过。维护登录态前先停自动触发。

## 验证

```powershell
.\.venv\Scripts\python.exe -m pytest -q tests/reader
node --check src/daily_checkin/reader/static/app.js
```

浏览器本地集成用例使用新建临时 profile，不访问 Linux.do；未安装浏览器时会明确跳过，
显式设置 `LINUXDO_TEST_BROWSER` / `LINUXDO_TEST_BROWSER_EXECUTABLE` 后缺失或启动失败则测试失败。

## 历史文档

- [云端部署（合并前版本，命令已按统一入口更新）](cloud-deployment.md)
- [验证记录](validation.md)
- [云电脑适配检查（2026-11-16）](cloud-readiness-2026-11-16.md)
- [设计与实现计划](superpowers/)

当前仍是待真实站点验收的版本：离线测试通过、localhost fixture 正常或页面能打开，
都不代表 Linux.do 已兼容，也不代表阅读一定计入或账号一定保级。
