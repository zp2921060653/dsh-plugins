# dsh-api-balance — 跟随当前模型的 API 余额

显示**当前会话所选模型所属供应商**的 API 余额；设置页里同时列出全部供应商。

| 位置 | 形态 |
| --- | --- |
| 对话输入框下方的信息行（`conversation.composer.dock`） | `🪙 DeepSeek ¥112.81 · 赠金 ¥2.50 刷新 充值` |
| 「设置 → API 余额」页面（`settings.section`，order -5，紧挨「账号与余额」） | 每个供应商一行 + 最近更新时间 + 刷新、充值 |

在模型选择器里换供应商，信息行立刻跟着换（读的是会话的模型选择投影，不需要重新请求）。

## 支持范围

| 路由类型 | 判定 | 余额来源 |
| --- | --- | --- |
| `deepseek-account` | 官方账号 OAuth | `deepseekAccount.getBalance`（平台钱包） |
| 任意 pi-ai 路由，baseURL 是 `api.deepseek.com` | 例如 `deepseek-official`、`deepseek` | `GET /user/balance`，`Authorization: Bearer <该路由的 apiKeyEnv>`；Key 经 `credentials` 服务解析（内置存储 → 环境变量 → `.env`） |
| 其他（如 `ark-plan` 火山方舟） | 基址不是 DeepSeek 平台 | 明确显示「不支持余额查询 · 该 API 没有公开的余额接口」 |

识别用的是运行时的 `llm.listProviders()` / `llm.listConfigurableProviders()` 加 `settings.describe()` 读到的供应商 profile（baseURL、apiKeyEnv、displayName），不写死供应商名单。

## 状态

- `ready`：显示**充值余额 + 赠金之和**；赠金非零时追加 `· 赠金 ¥2.50`；低于 `lowThreshold` 变警告色
- `signed-out`：官方账号未登录/登录失效 → 提示去「设置 → 账号与余额」
- `unconfigured`：API Key 未配置或被拒（401/403）→ 提示去「设置 → 模型」更新
- `unsupported`：该 API 没有余额接口
- `failed` / `error`：保留上一次的金额，只追加「更新失败，稍后自动重试」（红色只用在完全没有数据时）
- 数字格式与宿主「账号与余额」页一致：千分位、两位小数向下取整、不足一分显示 `<¥0.01`

## 端点

| 端点 | 说明 |
| --- | --- |
| `GET /dsh-api-balance/api/snapshot` | 一次返回全部供应商（Host 侧按 `refreshMs` 缓存） |
| `GET /dsh-api-balance/api/snapshot?refresh=1` | 跳过缓存强制刷新 |

响应：`{ ok, updatedAt, refreshMs, lowThreshold, showBonus, cached, providers: [{ id, name, kind, status, detail, available, wallets, bonusWallets, topUpUrl, reason, error }] }`。

`kind` 取 `account` / `deepseek-key` / `unsupported`；`wallets` 是充值钱包，`bonusWallets` 是赠金钱包。

## 原理

Host 半边按路由类型分别读余额，投影成 JSON 由同源路由提供给页面；页面只拿到金额，
拿不到 API Key、账号凭证或供应商配置。

## 配置

本包不导出 Config schema（当前 profile 里的链接插件无法解析 `@deepseek-ai/schemastery`），
config 原样传入并在 `apply` 内做范围收敛。在 profile 的 `cordis.patch.yml` 覆盖本行：

```yaml
- id: api-balance
  name: dsh-api-balance
  config:
    refreshMs: 60000      # 15000..600000，客户端轮询与 Host 缓存窗口
    lowThreshold: 10      # 低于该金额时高亮告警，0 关闭
    showBonus: true       # 是否读取赠金余额
```


## 验证

- 已实测：`GET /dsh-api-balance/api/snapshot` 返回 4 条路由的真实余额（`deepseek-official` / `deepseek` 走 `api.deepseek.com/user/balance`，`deepseek-account` 走账号钱包，`ark-plan` 标为不支持）。
- 已实测：`conversation.composer.dock` 与 `settings.section` 两处注册均为 active，客户端在页面上按 `refreshMs` 轮询。
- 已用 React 桩渲染过 7 种状态（就绪 / 有赠金 / 低余额 / 未配置 Key / 不支持 / 加载中 / 请求失败），文案与降级路径正确。
- 未覆盖：像素级观感与暗色主题（需要 DSH 页面截图），未登录/Key 被拒的真实观感，macOS / Linux。
## 限制

- 只为「DeepSeek 平台」和「官方账号」两类接口实现查询；别的厂商（含火山方舟）没有公开余额接口，显示为不支持。
- 一个路由若没有配置 API Key，显示「未配置 Key」，不会去猜。
- 「充值」在浏览器中打开 DeepSeek 平台充值页；非 DeepSeek 供应商不显示该入口。
- 没有会话（冷启动首屏、空白会话）时信息行不渲染，用设置页查看。
- 失败后不指数退避，仍按 `refreshMs` 重试。