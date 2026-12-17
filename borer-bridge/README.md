# dsh-borer — Borer 二进制分析插件

把 [borer](https://borer.lol) 0.3.4 自带的 **MCP 服务器**接入 DeepSeek Harness（DSH）。
不需要 Ghidra / IDA，也不需要另写一套工具：borer 的 42 个 MCP 工具和 40 个 `borer://` 资源原样可用。

- **包名**：`dsh-borer`　**插件行 id**：`borer-bridge`　**MCP 命名空间**：`borer`
- **已内置**：`bin/borer.exe`（官方 v0.3.4，x86_64 Windows，未修改）
- **显示名**：Borer 二进制分析 / Borer binary analysis

## 使用

工具按需加载，避免把 42 个工具的完整 schema 一开始就塞进上下文。

1. 调用 `borer_status` 查看连接状态。看到 `MCP server "borer": connected` 就绪。
2. 查看系统提示里的 “On-demand tools from MCP server borer” 目录，或用
   `mcp__borer__load_tools` 加载所需的原始工具名，例如：

   ```json
   { "tools": ["load_binary", "binary_info", "functions", "function_summary", "decompile", "xrefs", "query"] }
   ```

   加载后这些工具就是当前 Agent 的普通工具：`mcp__borer__load_binary`、
   `mcp__borer__functions`、`mcp__borer__decompile`、`mcp__borer__query` 等。
3. 载入一个二进制（一次一个；换文件再调 `load_binary`）：

   ```json
   { "path": "C:\\absolute\\path\\to\\sample.exe" }
   ```

4. 先看全貌，再读函数：

   ```json
   // mcp__borer__query
   { "uri": "borer://triage" }
   ```
   ```json
   // mcp__borer__function_summary
   { "address": "0x140001ca0" }
   ```
   ```json
   // mcp__borer__decompile
   { "address": "0x140001ca0", "detail": "full", "limit": 300 }
   ```

常用工具：`load_binary`、`binary_info`、`functions`、`function_summary`、
`decompile`、`decompile_batch`、`disassemble_function`、`xrefs`、`callgraph`、
`cfg`、`strings`、`search`、`find_function_by_string`、`read`、`hexdump`、
`search`、`query`、`script`、`set_name`、`set_comment`、`set_type`、
`save_project`、`load_project`、`annotations`、`types`。
完整列表（含输入 schema）用 `mcp__borer__load_tools` 的目录获取，或查阅
[Borer 自带的工具说明](https://borer.lol/docs/tools)。

### 读 `borer://` 资源

DSH 的 MCP 资源工具已经挂好，直接指定 `server: "borer"`：

- `list_mcp_resources { "server": "borer" }`
- `list_mcp_resource_templates { "server": "borer" }`
- `read_mcp_resource { "server": "borer", "uri": "borer://triage" }`
- 或使用工具 `mcp__borer__query { "uri": "borer://help" }`

其中值得先看的有 `borer://triage`、`borer://protection`、`borer://iocs`、
`borer://help`，以及 `borer://playbook/triage` 等 playbook 资源。

> DSH 的 MCP 客户端不暴露 MCP prompts（borer 的 4 个 prompt 以
> `borer://playbook/<name>` 资源提供，仍可读取）。

## 目录与持久化

插件把 borer 所有的可写目录都放在插件自己的 `data/` 下（可通过 `dataDir` 配置）：

| 位置 | 用途 |
| --- | --- |
| `data/cache` | `BORER_CACHE_DIR`：`index` 建立的伪 C 索引缓存（`borer://index`） |
| `data/output` | `BORER_OUTPUT_DIR`：`save_project`、`decompile_batch out=` 等输出根目录 |
| `data/tmp` | borer 的子进程临时目录（TEMP/TMP）：`reload` 的会话状态交接目录 |
| `data/symsrv` | `BORER_SYMCACHE`：`fetch_pdb` 下载的符号缓存 |

这样设置的原因是：在某些 Windows 环境下，borer.exe 在默认的 `%LOCALAPPDATA%\borer` 和
`%TEMP%` 下创建目录有时会被 Windows 拒绝（`os error 5`）。插件把 TEMP/TMP
指向 `data/tmp`，并把 borer 的缓存/输出/符号缓存也放进 `data/`，既不依赖
这些默认位置，也保留 borer 的正常 relay 会话（含 `reload` 保留已加载文件和注释）。

- **共享状态**：DSH 的 MCP 管理器在本进程内只有一个 `borer` 服务，所有对话和
  Agent 共用同一个 MCP 会话及同一份已加载程序。任一对话调用 `load_binary`
  都会替换所有人看到的目标；切换前先 `save_project`，必要时重新 `load_project`。
- 分析状态（已加载文件、名字、注释、类型）属于当前 MCP 会话，**不写回二进制**。
  改完名字/注释后要保留，调用 `save_project`（参数如 `{ "path": "bansui.json" }`，
  实际保存到 `data/output/bansui.json`）。`load_project` 的相对路径以 `dataDir`
  为基准，所以恢复时传 `{ "path": "output/bansui.json" }`（或绝对路径）。
- 重启 DSH 或重载本插件都会重新建立 borer 会话，之前未保存的会话状态会丢失。
- `set_name` / `set_comment` / `set_type` 默认 `dry_run=true`，传 `dry_run=false` 才生效。
- borer 的 `reload` 工具用于 borer 自身升级后热重载，不是重新载入目标二进制；
  换目标用 `load_binary` 或 `load_project`。

## 安装

已通过 DSH 的插件管理器注册为当前 profile 的本地 bundle。新环境可在 DSH 的
**Plugins** 页面选择本地目录安装，或使用插件管理器的 `install_bundle`：

```text
C:\Users\Administrator\Documents\deepseek-harness\default-workspace\dsh-plugins\borer-bridge
```

配置覆盖写在 profile 的 `cordis.patch.yml` 中（完整替换该行的 `config`）：

```yaml
- id: borer-bridge
  name: dsh-borer
  config:
    borerPath: ''              # 默认：插件内 bin/borer.exe；支持相对插件目录的路径
    dataDir: ''                # 默认：<插件目录>/data
    toolLoading: on-demand     # on-demand（默认）| eager（一次性注册全部 42 个工具）
    toolCallTimeoutMs: 120000  # 单次 MCP 工具/资源调用超时
    startupTimeoutMs: 30000    # MCP 连接 + 初始工具发现的启动预算
```

## 结构

```text
borer-bridge/
├── package.json          # dsh.bundle 清单、locale/icon 导出
├── cordis.patch.yml      # 插入 borer-bridge 插件行的 bundle 补丁
├── index.js              # 向 ctx.mcpManager 注册 borer MCP 服务器 + borer_status 工具
├── locale/{en,zh}.json   # 插件管理器显示名与说明
├── icon.svg              # 原创图标（钢蓝钻头 + 琥珀色火花）
├── docs/                 # 详情页（英文/中文共用一张无文字预览图 preview.svg）
├── bin/borer.exe         # 未修改的 borer 0.3.4 可执行文件
├── vendor/borer/         # borer 的 LICENSE、NOTICE、第三方许可与来源说明
└── data/                 # 运行时生成：cache / output / tmp / symsrv
```

## 限制

- 只处理 borer 0.3.4 本身支持的二进制（PE / ELF / Mach-O / raw）。反编译与模拟执行
  的平台支持范围见 borer README；不要把 borer 的输出当成经过证明的语义。
- MCP 会话共享一个已加载程序；一次只分析一个二进制。
- 插件不改变 borer 的工具行为或输出。`mcp__borer__reload` 在正常 relay 下可用，但
  仅用于升级 borer 自身；当前实现直接使用内置的 borer 0.3.4。
- `live_attach` 等动态分析工具沿用 borer 的只读语义与 Windows 限制。
- borer 的 `save_project` 只接受输出根目录内的路径（见上表）；不会写到插件目录外。

## 许可

插件包装代码为 MIT。`bin/borer.exe` 是 borer 上游的未修改可执行文件，按
**AGPL-3.0-only** 分发；原始许可、NOTICE 与第三方许可位于 `vendor/borer/`。
源码：<https://github.com/borer-lol/borer>（tag/v0.3.4，commit `232c869a085e`）。
