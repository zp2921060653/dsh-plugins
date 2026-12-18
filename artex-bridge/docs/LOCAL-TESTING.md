# 本机联调测试环境（Windows）

本页只记录当前开发机上的 ARTEX 0.7.2 发布版联调环境，**不是普通安装步骤**。
克隆仓库到其他机器后需要自备 ARTEX 服务、PostgreSQL 与令牌。

- 发布版目录：`D:\cx\ARTEX-release\artex-0.7.2-windows-amd64`
- 源码快照：`D:\cx\ARTEX`（`ARTEX-main.zip`，SHA-256 `0EF7F89E...1C8A03`）
- PostgreSQL 数据目录：`D:\cx\ARTEX-release\pgdata`（端口 5433，数据库 `artex`）
- PostgreSQL 可执行文件：`D:\cx\ARTEX-release\pgruntime\postgresql_binaries\postgresql-18.6.0-x86_64-pc-windows-msvc\bin\pg_ctl.exe`
- 本机登录结果（含令牌）：`D:\cx\ARTEX-release\artex-0.7.2-windows-amd64\local-auth.json`
- 插件本地配置 `dsh-plugins/artex-bridge/local-config.json` 只写了一个 `tokenFile` 指向上面这个文件；该配置被 `.gitignore` 忽略，不上传。

## 启动 / 停止

```powershell
$rel = 'D:\cx\ARTEX-release'
$pg = "$rel\pgruntime\postgresql_binaries\postgresql-18.6.0-x86_64-pc-windows-msvc\bin\pg_ctl.exe"

# 1) PostgreSQL
& $pg start -D "$rel\pgdata" -l "$rel\pg.log" -o '-p 5433' -w

# 2) ARTEX（仅开发机；Windows 不支持 Linux 的 agent 进程隔离）
$env:ARTEX_ALLOW_UNISOLATED = '1'
Start-Process "$rel\artex-0.7.2-windows-amd64\artex.exe" `
  -WorkingDirectory "$rel\artex-0.7.2-windows-amd64" `
  -RedirectStandardOutput "$rel\artex-0.7.2-windows-amd64\artex-run.log" `
  -RedirectStandardError "$rel\artex-0.7.2-windows-amd64\artex-run.err.log"

# 等待 /api/health 返回 200；首次启动需要 10–20 秒
# 3) 停止（先停 ARTEX 进程，再停 PostgreSQL）
Get-Process artex -ErrorAction SilentlyContinue | Stop-Process
& $pg stop -D "$rel\pgdata" -m fast -w
```

> `ARTEX_ALLOW_UNISOLATED=1` 仅用于本机测试。ARTEX 日志会打印
> `AGENT ISOLATION IS DEGRADED`，并明确说不要用于真实目标或生产凭据。
> 不要把这个环境当成对公网或第三方目标的测试实例。

如果使用 `Start-Process` 重定向日志，注意先确认目标日志文件没有同时被其他进程占用。
本机 POSTGRES 端口为 `5433`；ARTEX HTTP 是 `127.0.0.1:8787`，录制代理是 `127.0.0.1:8788`。

## 本机数据与令牌

ARTEX 的 `local-auth.json` 由本机测试流程生成，含 `password` 和 `token` 字段。
`dsh-artex` 只读取 `token` 字段，不读取密码。插件永远不会在工具输出、日志或错误信息里打印令牌；
`artex_status` 只显示令牌来源（文件路径或环境变量名）。

如果令牌失效/轮换：更新产生令牌的登录文件（或把 `local-config.json` 的 `tokenFile` 指向新文件），
然后在 DSH 的 Plugins 页面关闭再开启 ARTEX 插件，或再调用一次插件管理器的 `set_plugin` 重新加载。

## 已验证的本机数据

- ARTEX 0.7.2，build commit `1418228fc374b9df6bcb2fa1dded695571bf7ceb`。
- 任务 `1`（“ARTEX 本地冒烟测试”，状态 `paused`），可见漏洞 2 条、资产覆盖率、报告等。
- 本次联调只调用了只读工具；没有在真实 ARTEX 任务上创建新任务或启动复测。
  两个写工具的行为由 `test/mcp-server.test.mjs` 对 mock HTTP API 验证。
