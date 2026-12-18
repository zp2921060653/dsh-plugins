# dsh-artex — ARTEX 渗透测试控制台插件

把 [ARTEX](https://github.com/BaaRai/ARTEX) 官方的 MCP stdio 服务器接入 DeepSeek Harness（DSH）。
模型可以直接查看 ARTEX 的任务、漏洞、覆盖率、覆盖前沿、出站策略与报告，也可以创建任务、启动漏洞复测。

- **包名** `dsh-artex`　**插件行 id** `artex-bridge`　**MCP 命名空间** `artex`
- **内置服务器** `bin/artex-mcp-server.exe`：从 `D:\cx\ARTEX` 的官方 `cmd/artex-mcp-server` 源码编译，未改源码；AGPL-3.0
- **DSH 版本** `^0.3.0-rc.4`（在 0.3.0-rc.4 上验证）
- **前提**：已有运行中的 ARTEX 服务（默认 `http://127.0.0.1:8787`）和有效的操作员令牌；**本插件不启动 ARTEX 或 PostgreSQL**

## 快速开始

1. 确认 ARTEX 服务已启动，并配置操作员令牌（`tokenEnv` / `tokenFile` / `token`，见下文）。
2. 调用原生工具 **`artex_status`**：看到 `MCP server "artex": connected`、`ARTEX API: reachable`、`Auth: accepted` 即就绪；若不是，它会给出下一步。
3. 调用 `mcp__artex__*`：

   ```json
   // mcp__artex__artex_list_tasks
   {}
   ```
   ```json
   // mcp__artex__artex_get_task_report
   { "task_id": "1" }
   ```
   ```json
   // mcp__artex__artex_create_task
   {
     "name": "授权测试任务",
     "description": "仅测试我有明确授权的目标及范围",
     "goal": "验证已定义的安全假设并保留证据",
     "task_mode": "goal"
   }
   ```

默认 `toolLoading: eager`，10 个 `mcp__artex__artex_*` 工具会直接出现在工具列表；
设为 `on-demand` 时，先用 `mcp__artex__load_tools` 加载原始名称（如 `["artex_health","artex_list_tasks"]`）。

## 工具

内置官方服务器共 10 个工具（DSH 中加 `mcp__artex__` 前缀）：

| DSH 工具名 | 读写 | 作用 |
| --- | --- | --- |
| `mcp__artex__artex_health` | 只读 | ARTEX 健康状态、版本、构建提交 |
| `mcp__artex__artex_list_tasks` | 只读 | 任务列表与活动任务 |
| `mcp__artex__artex_get_task` | 只读 | 按 `task_id` 查看任务详情 |
| `mcp__artex__artex_list_findings` | 只读 | 漏洞列表；可选 `task_id` 过滤 |
| `mcp__artex__artex_get_task_coverage` | 只读 | 任务的资产覆盖率与缺口 |
| `mcp__artex__artex_get_task_frontier` | 只读 | 覆盖率前沿；可选 `limit`（1–200） |
| `mcp__artex__artex_get_task_egress` | 只读 | 任务的出站白名单与代理决策 |
| `mcp__artex__artex_get_task_report` | 只读 | 任务的结构化漏洞报告 |
| `mcp__artex__artex_create_task` | **写** | 创建任务：`description`、`goal`，可选 `name`、`task_mode`、`coverage_profile` |
| `mcp__artex__artex_start_finding_retest` | **写** | 按 `finding_id` 启动独立复测，可选 `notes` |

另外，原生 **`artex_status`**（只读）检查 MCP 连接、ARTEX 可达性、令牌是否被接受，并给出下一步；**绝不打印令牌**。

**安全边界**：`artex_create_task` 与 `artex_start_finding_retest` 会改变 ARTEX 状态。
MCP **不能批准目标门控或命令拦截请求**；这些审批只留在 ARTEX Web UI。仅可对自己有明确授权的系统使用 ARTEX。

## 配置

在 profile 的 `cordis.patch.yml` 中覆盖 `artex-bridge` 行的 `config`（插件目前没有独立的 UI 配置表单）：

```yaml
- id: artex-bridge
  name: dsh-artex
  config:
    artexUrl: http://127.0.0.1:8787   # 默认取环境变量 ARTEX_URL 或此地址；非回环地址必须用 https
    tokenEnv: ARTEX_TOKEN             # 默认环境变量名
    tokenFile: ''                     # 原始令牌，或含 token/access_token 的 JSON（如 local-auth.json）
    token: ''                         # 直接令牌（不推荐提交到仓库）
    toolLoading: eager                # eager（默认）| on-demand
    toolCallTimeoutMs: 60000
    startupTimeoutMs: 30000
    mcpServerPath: ''                 # 默认内置 bin/artex-mcp-server.exe
    dataDir: ''                       # 默认 <插件目录>/data
```

- 令牌解析优先级：`token` → `tokenEnv` 环境变量 → `tokenFile`。
- 令牌只在插件激活时读取；轮换后需重新加载插件。
- **非回环主机必须用 `https://`**，因为令牌通过 `Authorization: Bearer` 发送，明文 HTTP 会泄露它。
- `local-config.json`（插件目录下、被 `.gitignore` 忽略）可覆盖上面的默认值，供本机保存 `tokenFile` 路径；显式行配置优先。
- 当前开发机的 `local-config.json` 指向 `D:/cx/ARTEX-release/artex-0.7.2-windows-amd64/local-auth.json`；
  这是**当前开发机**的配置，克隆仓库后请创建自己的 `local-config.json` 或设置环境变量。

本机 ARTEX 发布版测试环境的启动/停止命令、PostgreSQL 目录与隔离注意事项见 [docs/LOCAL-TESTING.md](docs/LOCAL-TESTING.md)。
其中 `ARTEX_ALLOW_UNISOLATED=1` 只是 Windows 开发机的测试模式，**绝不可用于真实外部目标或生产凭据**。
任务的暂停/继续、审批、资产详情等 MCP 未覆盖的操作请使用 ARTEX Web UI。

## 测试

```powershell
# 任意 Node >= 20.11；也可用 DSH 自带 Node（ELECTRON_RUN_AS_NODE=1）
node test/unit.mjs
node test/mcp-server.test.mjs
```

- `test/unit.mjs`：包装层单测（配置/令牌解析、URL 安全校验、`artex_status` 各状态、错误路径）。
- `test/mcp-server.test.mjs`：启动内置 `artex-mcp-server.exe` 与本地 mock ARTEX HTTP 服务，验证**全部 10 个工具**的路由、方法、鉴权头、请求体和无效 ID 错误路径；不访问真实 ARTEX。
- 上游 ARTEX 自测：在 `D:\cx\ARTEX` 中以 Go 1.26.11 执行 `go test ./cmd/artex-mcp-server` 通过。
- 实机联调：对运行中的 ARTEX 0.7.2 调用过所有 8 个只读官方工具以及 `artex_status`，返回了任务 1、2 条漏洞、覆盖率、前沿、出站策略和报告。
  两个写工具（`artex_create_task`、`artex_start_finding_retest`）**仅对 mock API 验证**，未在真实 ARTEX 上创建任务或复测，以免污染本机数据。
- 未验证：DSH Plugins 页面里的实际渲染（图标、中英文详情页、主题/窄屏）受本地 Web 登录与桌面权限限制未检查；图标和预览 SVG 已在独立浏览器中确认可渲染。

## 目录

```text
artex-bridge/
├── package.json / cordis.patch.yml
├── index.js                 # 注册官方 MCP 服务器、artex_status、令牌/URL 校验
├── local-config.json        # 本机令牌路径（gitignore，不上传）
├── locale/{en,zh}.json      # 插件管理器显示名与说明
├── icon.svg                 # 原创图标（紫色目标雷达 + 琥珀中心 + 青绿验证勾）
├── docs/                    # DETAIL.md / DETAIL.zh.md / preview.svg / LOCAL-TESTING.md
├── bin/artex-mcp-server.exe # 编译产物 + SHA256SUMS.txt
├── vendor/artex/            # ARTEX AGPL-3.0 LICENSE、官方 MCP 文档、来源与构建记录
├── test/                    # unit.mjs + mcp-server.test.mjs
└── data/                    # 运行时 cwd（gitignore）
```

## 限制

- 官方 MCP 服务器只有 10 个工具，没有 MCP 资源、提示词，也不提供暂停/继续、审批或删除操作。
- 官方 HTTP 客户端拒绝重定向（防止令牌外泄），单次请求 30 秒超时，响应上限 512 KiB。
- DSH 侧的超时由 `toolCallTimeoutMs`（默认 60 秒）约束；大报告可能超过 512 KiB 被官方服务器截断。
- 一个 DSH 进程只有一个 `artex` MCP 连接，由进程内各对话共享；它不会自动登录或刷新令牌。
- 本插件不修改 ARTEX 源码或数据库；写工具的效果与直接调用 ARTEX API 相同。
- 开发机的 Windows ARTEX 运行在 `ARTEX_ALLOW_UNISOLATED=1` 降级模式，仅作功能验证。

## 许可

DSH 包装代码为 MIT。`bin/artex-mcp-server.exe` 编译自 ARTEX（AGPL-3.0）的 `cmd/artex-mcp-server`；
原许可与构建/来源记录见 `vendor/artex/`。上游仓库：<https://github.com/BaaRai/ARTEX>。
