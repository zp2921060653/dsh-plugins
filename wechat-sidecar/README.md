# dsh-wechat

给 DeepSeek Harness（DSH）用的本机微信读取插件：通过内置的 CarLens 微信 sidecar
**只读**读取当前电脑上所有本地微信账号的会话和消息；读取前先让你手动选会话。

> 数据去向：工具返回的消息会作为普通工具结果进入当前 DSH 会话，因此会写入本机会话日志，
> 并发送给当前会话使用的模型服务商。插件本身不联网、不监听端口、不上传文件。
> 解密后的图片会保存到本地图片目录（默认 `~/.dsh/wechat-images`；若 Host 设置了
> `DSH_PROFILE_DIR` 则为 `<DSH_PROFILE_DIR>/wechat-images`），
> 便于用 `read_image` 查看；需要时请自行清理该目录。

## 手动选会话（默认流程）

这个插件按“先选会话，再读消息”工作，而不是让模型一次读全部会话：

1. 用户没指定会话时，DSH 先用 `wechat_sessions` 取少量候选
   （默认跨全部本机微信账号取最近 10 个，或用 `query` 按名字筛选），不会把完整会话列表贴进对话。
2. DSH 用 `ask_user_question` 把候选交给你手动点选（当前 agent 没有这个工具时改用文字编号提问）。
3. 你选中哪个会话，DSH 才用 `wechat_messages` 读那个会话的消息（带上该会话的 `account`），
   不会顺带读取其他会话。

这套流程同时写在工具说明和内置技能 `wechat-selected-chat` 里。技能可以通过 DSH 的
`skill` 工具按需加载；它规定了候选数量、选项格式、翻页和搜索限制。

## 多个微信账号

- 插件会从微信配置目录发现全部本地账号，并为每个账号单独缓存。
- `wechat_sessions` 默认跨全部账号；每条会话带 `account`（目录名）和 `account_label`（掩码 wxid）。
  读消息或限定会话搜索时，把这个 `account` 传给对应工具。
- `wechat_messages` / `wechat_sns` 省略 `account` 时只读最近活跃账号；跨账号请先
  `wechat_sessions` 并把结果里的 `account` 带上。
- 设置了 `dbDir` 时插件只读指定账号；设置了 `keysFile` 时只用于最近活跃账号（单账号模式）。

## 转发聊天记录

微信应用消息里的“群聊的聊天记录”/合并转发记录（appmsg type 19）包含一个内嵌的
`recorditem` XML；插件会解析它：

- `wechat_messages` 仍把这类消息显示为一条“应用消息”，并提示转发记录有多少条；
- 需要看里面内容时调用 `wechat_record`，传 `account`、`chat`（username）和消息 `id`；
- 每条记录项返回序号、类型（文本/图片/其他）、发送人、时间和文本（或 `[图片]` 占位）；
  默认每页 20 条，可用 `offset`/`limit` 翻页；
- 文本记录项直接返回；图片记录项可以再用 `wechat_image`（带 `item=#序号`）解密查看；
  语音、视频目前只显示类型/占位。

`wechat_record` 依赖插件内置 `python/wechat_sidecar/parse.py` 的转发记录解析扩展。
如果把 `sidecarDir` 指向未包含这段扩展的原项目源码，其他工具仍可用，但 `wechat_record`
会返回 `record_unavailable`。

## 图片

`wechat_image` 支持两类图片：

- 普通图片消息（`wechat_messages` 里的 `[图片]`，传 `message_id`）；
- 转发聊天记录里的图片（再传 `item=<wechat_record 的 #序号>`）。

它会把图片解密到本地图片目录并返回路径；随后用 DSH 的 `read_image` 读取该路径查看。

微信 4.x 的 `.dat` 图片可能是旧版 XOR、V1（固定 AES key）或 V2
（AES-128-ECB + XOR，AES key 只在微信查看图片时临时存在于进程内存）。
如果工具提示找不到图片密钥，请先在微信里点开一张图片（最好就是目标聊天记录里的图片），
然后重试。图片密钥只在 worker 内存里缓存，不写入磁盘。

部分普通图片是 `wxgf` 容器（H.265/HEVC 流）。插件会提取首帧并用 ffmpeg 转成 JPEG；
这需要安装 `imageio-ffmpeg` 或让 `ffmpeg` 在 PATH 中。动态 wxgf 只返回首帧。

当前转发聊天记录里的图片读取的是微信本地缓存中的预览图（如 `RecTmp/.../Bubble/<n>_b`）；
如果本地没有缓存，需要先在微信里打开该聊天记录/图片再试。原图若未缓存，插件不会自动联网下载。

## 工具

| 工具 | 作用 |
| --- | --- |
| `wechat_status` | 微信进程、默认账号数据状态、缓存计数、所有可用账号；首次调用只刷新默认账号到本地缓存 |
| `wechat_sessions` | 跨全部账号列出会话（按最后活跃时间倒序；默认只返回 10 个），可按名称/用户名筛选、按群聊/单聊过滤、分页 |
| `wechat_messages` | 读取一个会话的消息；带 `account`，支持 `since_id` 增量和 `before_id` 向前翻页 |
| `wechat_record` | 展开一条转发聊天记录（“群聊的聊天记录”）；按序返回文本/图片占位、发送人和时间，默认每页 20 项 |
| `wechat_image` | 解密一张普通图片消息或转发记录图片，保存到本地图片目录并返回文件路径；用 `read_image` 查看 |
| `wechat_search` | 按普通字符串搜索消息正文（大小写不敏感，非正则；默认跨全部账号、10 条匹配） |
| `wechat_refresh` | 立即重新提取密钥、解密并解析，默认刷新全部账号 |
| `wechat_sns` | 读取朋友圈；仅在配置 `includeSns: true` 时注册；默认最近活跃账号，`account=all` 读全部 |

典型用法：

1. 先由你选定会话：说出联系人或群名，或让 DSH 把最近少量会话（跨账号）列成选项让你点。
2. `wechat_messages` 传选中的 `username` 和 `account` 读最近消息。
3. 消息很多时用 `before_id` 向前翻；定时跟进用上一次返回的 `next_since_id` 作为 `since_id`。
4. 只有你明确要求搜索时才用 `wechat_search` 搜关键词定位，再读上下文。
5. 超长消息默认截断；需要读全文时给 `wechat_messages`/`wechat_search` 传
   `max_chars`（100-50000）。

## 安装

本插件是 DSH bundle，目录本身即可安装：

- 在 DSH 的 **插件** 页面用 **Add plugin** 选择本目录；或
- 让 DSH 调用 `plugin_manager` 的 `install_bundle`，目标指向本目录。

安装后 profile 里会出现 `wechat` 插件行，对应工具会注册到当前会话。
修改配置后需要重载插件（例如在插件列表中关闭再启用）。

## 环境要求

- Windows，微信 4.x 已登录（原 sidecar 目前只支持 Windows）。
- Python 3.10+，建议 3.14。
- Python 包：`cryptography`（或 `pycryptodome` 作为回退）。
  Python 3.14 以下还需要 `zstandard`；Python 3.14+ 可用标准库 `compression.zstd`。
- 读取 `wxgf/HEVC` 图片需要 `ffmpeg`：优先使用 `imageio-ffmpeg` 自带的二进制，
  否则从 PATH 查找。只取首帧转成 JPEG。

在目标 Python 中安装依赖：

```powershell
python -m pip install cryptography pycryptodome zstandard imageio-ffmpeg
```

如果 `python` 不在 DSH 的 PATH 中，在插件配置里设置 `pythonPath`（如
`D:\cx\Python314\python.exe`）。

## 配置

可在 profile 的 `cordis.patch.yml` 覆盖 `id: wechat` 这一行的 `config`
（覆盖会替换整份 config，未写的键使用默认值）：

| 键 | 默认 | 说明 |
| --- | --- | --- |
| `pythonPath` | `''` | 指定 Python 可执行文件；空=从 `python`/`python3`/`py` 自动探测，也读取 `WECHAT_SIDECAR_PYTHON`、`CARLENS_WECHAT_PYTHON` |
| `sidecarDir` | `''` | 包含 `wechat_sidecar` 包的目录（原项目的 `client` 目录）；空=使用插件内置副本 |
| `dbDir` | `''` | 显式指定微信 `db_storage` 路径；空=自动定位最近活跃账号 |
| `keysFile` | `''` | 使用已导出的密钥 JSON 代替内存扫描（敏感文件，自行保管） |
| `imageDir` | `''` | 解密图片保存目录；空=`~/.dsh/wechat-images`（Host 设置了 `DSH_PROFILE_DIR` 时用 `<DSH_PROFILE_DIR>/wechat-images`） |
| `includeSns` | `false` | 是否同时解密/解析朋友圈并注册 `wechat_sns` |
| `autoRefreshSeconds` | `60` | 缓存过期秒数；0=不自动刷新，只能显式调用 `wechat_refresh`；刷新失败时保留缓存并提示，本轮时间内不反复重试 |
| `maxMessageChars` | `6000` | 单条消息/朋友圈正文返回上限，超出标 `text_truncated` 并保留原长度 |
| `refreshTimeoutMs` | `180000` | 单次 worker 请求超时（毫秒），包括首次读取和刷新 |

插件不提供设置页或 DSH `Config` schema：配置只通过 profile patch 传给 `apply`，
键名区分大小写，未识别的键会被忽略。改完配置后请重载插件。

示例覆盖：

```yaml
- id: wechat
  name: dsh-wechat
  config:
    pythonPath: D:\cx\Python314\python.exe
    autoRefreshSeconds: 120
```

## 实现方式

- DSH Host 插件按需启动一个 Python 子进程，双方用 **逐行 JSON（stdio）** 通信；
  没有本地 HTTP 端口，也不读取或写入插件目录之外的配置。
- Python worker 调用 sidecar 的 `WeChatPipeline`（取密钥 -> SQLCipher 解密 -> 解析），
  在内存中按账号缓存解析结果；消息/搜索/翻页/合并跨账号结果都在 Python 侧完成。
- 内置 `parse.py` 新增了转发聊天记录的解析：消息加载时把 appmsg type 19 的
  `recorditem` 解析成记录项，供 `wechat_record` 分页读取，不把全部记录塞进历史消息结果。
- 新增 `python/wechat_image.py`：解析图片 `.dat`（旧 XOR / V1 / V2）、从微信进程内存
  扫描 V2 图片 AES 密钥（只保留在 worker 内存）、定位普通图片附件与转发记录的
  `RecTmp` 缓存，并保存解密后的图片。
- 新增的 `wechat_search` 和最近消息/向前翻页逻辑在 `python/worker.py` 中实现；
  原 sidecar 源码未修改。
- 插件通过 `ctx.skills` 注册 `wechat-selected-chat` 技能，并通过工具描述强制
  “先让用户选会话、再一次只读一个会话”的流程。
- 解密后的明文只放在系统临时目录，`WeChatPipeline` 解析完成后立即删除；
  缓存里保留的是解析后的内存对象。
- 如果明文临时目录删除失败，刷新结果和后续数据结果会带出“明文清理失败”警告，
  提示检查系统临时目录里的 `carlens_wechat_*` 并手动清理。
- 会话、消息、搜索和朋友圈结果都会附带数据时间（`data_as_of`）和掩码账号，
  避免刷新失败或切换账号后误以为读到的是最新账号的数据。
- 跨账号列表/搜索会给每条结果带上 `account`，并给出每个账号的数据时间。
- 插件不记录消息正文和搜索词。Python 侧日志只输出计数、耗时和错误类型。
- worker 会把原 sidecar 错误信息中的 `--db-dir`/`--keys-file` 替换成插件配置名
  `dbDir`/`keysFile`。

## 内置源码

`python/wechat_sidecar/` 是原项目 `D:\DSH工作区\二手车\carLens\client\wechat_sidecar`
源码的只读副本（不含 `tests/` 与 `__pycache__/`）。原 sidecar 的安全边界保持不变：

- 只读微信数据目录和微信进程内存；不注入、不 hook、不修改微信文件；
- 明文临时副本解析后删除（`--keep-temp` 未暴露给本插件）；
- 原 sidecar 的本地 HTTP 服务未启用（本插件走 stdio）。

如果希望跟随原项目更新，安装后把 `sidecarDir` 指到原项目的 `client` 目录即可；
此时 worker 使用外部源码，但搜索/翻页逻辑仍来自本插件。

## 验证状态

本机（Windows / DSH 0.3.0-rc.2 / Python 3.14）已验证：

- `wechat` bundle 安装与启用；
- 工具注册与 schema 校验；
- 技能 `wechat-selected-chat` 注册成功并可由 `skill` 工具加载；
- 默认 `wechat_sessions`/`wechat_search` 的候选/匹配数量已降到 10，避免默认输出过大；
- 本机 3 个账号都能加载，跨账号会话列表共 323 个；
- 跨账号按名字查询能定位到其他账号里的指定单聊，并把返回的 `account` 传给 `wechat_messages` 成功读取；
- 一条真实的“群聊的聊天记录”应用消息可展开：本机样本共 38 个记录项（15 条文本、23 个图片占位）；
- 图片路径已验证：从微信进程内存取得 V2 AES 密钥，解密一条转发记录预览图为 JPEG；
  普通图片消息（wxgf/HEVC）经 ffmpeg 选取有内容的帧转 JPEG，均用 `read_image` 查看成功；
- 真实读取当前登录微信的会话与消息、`since_id`/`before_id` 翻页、字符串搜索；
- 首次读取后 `data_as_of`/账号、`next_since_id`、无效 `kind` 报错、`max_chars` 覆盖；
- 可选 `includeSns: true` 路径（本机读到 10 条朋友圈）；
- `sidecarDir` 指向原项目 `client` 目录时仍能正常读取；
- 首次读取/刷新后的临时明文清理（由原 sidecar 的测试与本机真实 pipeline 覆盖）。

未覆盖：

- 多账号切换后的自动选择（sidecar 取最近活跃账号；需要指定时用 `dbDir`）；
- 微信未登录/退出时的 UI 交互（会通过工具错误返回原因）；
- 其它 DSH 版本与其它平台。
- 明文临时目录删除失败时的 UI 展示未做过故障注入验证（代码会带出警告）。

## 已知限制

- 只支持 Windows 微信 4.x；不支持微信 3.x 或 macOS。
- 只读取本地数据库里已经落盘的消息；未落盘/纯内存的即时消息可能要等微信写入后刷新才可见。
- 非文本消息（图片、语音、文件、小程序、引用/合并转发等）只返回 sidecar 能解析出的
  可读文本/类型，不会下载或识别媒体内容。
- 不同账号可能存在同名联系人；这种时候必须用 `account` 区分，跨账号按显示名搜索也可能返回多个候选。
- 超长正文默认按 `maxMessageChars` 截断，可用工具参数 `max_chars` 提高单次上限。
- 转发聊天记录里的图片读取的是本地缓存预览图；语音/视频只显示类型占位。
- 普通图片若是 `wxgf/HEVC`，只取首帧转 JPEG；没有 ffmpeg 时会提示安装依赖。
- 朋友圈默认关闭；开启后只返回 sidecar 解析出的动态元数据和文本。
- 账号密钥来自对当前微信进程内存的只读扫描；微信重启/切号后如果刷新失败，可先确认微信已登录再试。

## 开发自测

需要 Node.js 20+；`dev/smoke.mjs` 还需要本机微信已登录：

```powershell
node dev/schema-check.mjs   # 校验工具 schema 和结果渲染，不接触微信
node dev/smoke.mjs          # 真实读取会话/消息/翻页/搜索/刷新，只打印计数和 id
```
