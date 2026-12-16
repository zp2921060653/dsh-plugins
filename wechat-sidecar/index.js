// dsh-wechat — read the WeChat account signed in on this PC from DSH tools.
//
// A Host plugin that owns one Python sidecar child process (bundled under
// python/wechat_sidecar). The worker speaks JSON lines over stdio, with no
// local port or network access. Tool results are ordinary tool results, so
// anything returned here enters the current DSH session and reaches the
// current model.

import { WeChatManager, normalizeConfig } from './lib/wechat-manager.js'
import { loadSkillDefinition } from './lib/skill.js'

export const name = 'dsh-wechat'
export const inject = ['tools']

// ---------------------------------------------------------------------------
// Tool definition helpers (kept local so a linked workspace bundle does not
// depend on Host-internal packages being resolvable).
// ---------------------------------------------------------------------------

function convertParam(spec) {
  const source = spec && typeof spec === 'object' ? spec : {}
  const out = {}
  if (source.description != null) out.description = String(source.description)
  const type = source.type
  if (!type || type === 'json') return out
  out.type = type
  if (type === 'array') {
    const items = source.items
    if (items && typeof items === 'object') {
      if (items.type === 'object' && items.properties) {
        const nested = toJsonSchema(items.properties)
        if (items.additionalProperties != null) nested.additionalProperties = items.additionalProperties
        out.items = nested
      } else {
        out.items = convertParam(items)
      }
    } else {
      out.items = {}
    }
  } else if (type === 'object' && source.properties) {
    const nested = toJsonSchema(source.properties)
    out.properties = nested.properties
    if (nested.required) out.required = nested.required
  }
  return out
}

function toJsonSchema(parameters) {
  const properties = {}
  const required = []
  for (const [key, raw] of Object.entries(parameters || {})) {
    const spec = raw && typeof raw === 'object' ? { ...raw } : {}
    const isRequired = spec.required === true
    delete spec.required
    if (isRequired) required.push(key)
    properties[key] = convertParam(spec)
  }
  const schema = { type: 'object', properties }
  if (required.length) schema.required = required
  return schema
}

function defineTool(definition) {
  return { ...definition, parameters: toJsonSchema(definition.parameters) }
}

function lossless(value) {
  if (value === undefined || value === null) return null
  const kind = typeof value
  if (kind === 'string' || kind === 'boolean') return value
  if (kind === 'number') return Number.isFinite(value) ? value : null
  if (kind !== 'object') return null
  if (Array.isArray(value)) return value.map(lossless)
  if (value instanceof Uint8Array) return Buffer.from(value).toString('base64')
  const out = {}
  for (const [key, inner] of Object.entries(value)) {
    if (inner === undefined || typeof inner === 'function' || typeof inner === 'symbol') continue
    out[key] = lossless(inner)
  }
  return out
}

function failure(prefix, value) {
  const code = value.code ? ' [' + value.code + ']' : ''
  return [{ type: 'text', text: prefix + ': ' + (value.error || '未知错误') + code }]
}

function oneLine(text) {
  return String(text == null ? '' : text).replace(/\r?\n/g, ' ⏎ ')
}

function summaryLines(summary) {
  if (!summary) return []
  const lines = []
  lines.push(
    '账号 ' + (summary.account_masked || '未知')
    + ' · 会话 ' + summary.sessions + '（群 ' + summary.groups + ' / 单聊 ' + summary.singles + '）'
    + ' · 消息 ' + summary.messages,
  )
  lines.push(
    '密钥 ' + summary.keys_found + '/' + summary.keys_total
    + ' · 解密库 ' + summary.decrypted
    + ' · 消息表 ' + summary.message_tables
    + ' · 耗时 ' + (Number(summary.elapsed_ms || 0) / 1000).toFixed(1) + 's',
  )
  if (summary.failed && summary.failed.length) {
    lines.push('失败库: ' + summary.failed.map((item) => (item.db || '?') + '（' + (item.reason || '?') + '）').join('; '))
  }
  if (summary.warnings && summary.warnings.length) {
    lines.push('警告: ' + summary.warnings.join('; '))
  }
  const warnedCleanup = (summary.warnings || []).some((item) => String(item).includes('明文临时目录删除失败'))
  if (summary.temp_removed === false && !warnedCleanup) {
    lines.push(
      '明文清理失败: 解密后的明文临时目录删除失败；请检查系统临时目录中的 '
      + 'carlens_wechat_* 并手动清理。',
    )
  }
  return lines
}

function provenanceLine(value) {
  const account = value && value.account_label ? value.account_label : '未知'
  const id = value && value.account ? ' [' + value.account + ']' : ''
  return '数据: 截至 ' + (value.data_as_of || '未知时间')
    + ' · 账号 ' + account + id
}

function sourcesLine(value) {
  const sources = Array.isArray(value.sources) ? value.sources : []
  if (!sources.length) return provenanceLine(value)
  if (sources.length === 1) return provenanceLine(sources[0])
  return '数据来源: ' + sources.map((source) => (
    (source.account_label || '未知')
    + (source.account ? ' [' + source.account + ']' : '')
    + ' 截至 ' + (source.data_as_of || '未知时间')
  )).join('；')
}

const OUT = {
  type: 'object',
  additionalProperties: true,
  properties: {
    ok: { type: 'boolean' },
    error: { type: 'string' },
  },
}

const STATUS_PARAMS = {
  load: {
    type: 'boolean',
    description: '缓存缺失或过期时是否读取一次微信数据（默认 true）；false 只查看状态，不触发读取。',
  },
}

const SESSIONS_PARAMS = {
  account: {
    type: 'string',
    description: '账号标识（结果里的 account，或 wxid/目录名）；省略或 all = 全部本机账号。',
  },
  query: { type: 'string', description: '按会话显示名或 username 的子串筛选（可选）。' },
  kind: { type: 'string', description: '会话类型：all（默认）/ group（群聊）/ single（单聊）。' },
  limit: { type: 'integer', description: '本页最多返回多少个会话（默认 10，最大 200）。' },
  offset: { type: 'integer', description: '跳过前多少个会话（默认 0）。' },
}

const MESSAGES_PARAMS = {
  account: {
    type: 'string',
    description: '账号标识（wechat_sessions 返回的 account）；省略 = 最近活跃账号。跨账号请先 wechat_sessions，再按结果传入。',
  },
  chat: {
    type: 'string',
    required: true,
    description: '会话标识：wechat_sessions 返回的 username、Msg 表 hash，或能唯一匹配的显示名。',
  },
  limit: { type: 'integer', description: '本页最多返回多少条消息（默认 20，最大 200）。' },
  since_id: { type: 'integer', description: '只返回 id 大于它的消息（增量读取新消息）；与 before_id 不能同时使用。' },
  before_id: { type: 'integer', description: '只返回 id 小于它的消息（向前翻更早消息）；与 since_id 不能同时使用。' },
  max_chars: {
    type: 'integer',
    description: '单条正文本次最多返回多少字符（100-50000）；省略则使用配置 maxMessageChars。用于读取被截断的长消息。',
  },
}

const SEARCH_PARAMS = {
  account: {
    type: 'string',
    description: '账号标识；省略或 all = 搜索全部账号。',
  },
  query: { type: 'string', required: true, description: '在消息正文中搜索的普通字符串（大小写不敏感，不是正则）。' },
  chat: { type: 'string', description: '只在这个会话内搜索（username、hash 或唯一显示名）；省略则搜索全部会话。' },
  limit: { type: 'integer', description: '本页最多返回多少条匹配（默认 10，最大 100）。' },
  offset: { type: 'integer', description: '跳过前多少条匹配（默认 0）。' },
  max_chars: {
    type: 'integer',
    description: '每条匹配正文本次最多返回多少字符（100-50000）；省略则使用配置 maxMessageChars。',
  },
}

const RECORD_PARAMS = {
  account: {
    type: 'string',
    description: '账号标识（wechat_messages 结果里的 account）；省略 = 最近活跃账号。',
  },
  chat: {
    type: 'string',
    required: true,
    description: '会话标识（wechat_messages 结果里的 username、hash 或唯一显示名）。',
  },
  message_id: {
    type: 'integer',
    required: true,
    description: 'wechat_messages 里那条转发聊天记录消息的 id。',
  },
  offset: { type: 'integer', description: '从第几条记录项开始（默认 0）。' },
  limit: { type: 'integer', description: '本页最多返回多少条记录项（默认 20，最大 200）。' },
  max_chars: {
    type: 'integer',
    description: '每条文本记录项本次最多返回多少字符（100-50000）；省略则使用配置 maxMessageChars。',
  },
}

const IMAGE_PARAMS = {
  account: {
    type: 'string',
    description: '账号标识（wechat_messages 结果里的 account）；省略 = 最近活跃账号。',
  },
  chat: {
    type: 'string',
    required: true,
    description: '会话标识（wechat_messages 结果里的 username、hash 或唯一显示名）。',
  },
  message_id: {
    type: 'integer',
    required: true,
    description: '要读取的图片消息或转发聊天记录消息的 id（wechat_messages 里的 [id]）。',
  },
  item: {
    type: 'integer',
    description: '转发聊天记录里的记录项序号（wechat_record 里的 #序号）；普通图片消息省略。',
  },
}

const SNS_PARAMS = {
  account: {
    type: 'string',
    description: '账号标识；省略 = 最近活跃账号，all = 全部账号。',
  },
  limit: { type: 'integer', description: '本页最多返回多少条朋友圈（默认 10，最大 50）。' },
  offset: { type: 'integer', description: '跳过前多少条朋友圈（默认 0）。' },
  max_chars: {
    type: 'integer',
    description: '每条朋友圈正文本次最多返回多少字符（100-50000）；省略则使用配置 maxMessageChars。',
  },
}

const REFRESH_PARAMS = {
  account: {
    type: 'string',
    description: '账号标识；省略或 all = 刷新全部本机账号。',
  },
}

function renderStatus(_args, value) {
  if (!value || typeof value !== 'object') return [{ type: 'text', text: String(value) }]
  if (value.ok === false) return failure('微信状态读取失败', value)
  const lines = []
  lines.push(
    '微信本地读取: ' + (value.loaded ? '已加载' : '尚未加载')
    + (value.stale ? '（缓存已过期）' : ''),
  )
  const wx = value.wechat || {}
  lines.push(
    '微信进程: ' + (wx.running === true ? '运行中' : wx.running === false ? '未运行' : '未知')
    + (Array.isArray(wx.pids) && wx.pids.length ? '（PID ' + wx.pids.join(', ') + '）' : ''),
  )
  if (wx.error) lines.push('进程检测: ' + wx.error)
  if (value.last_refresh_at) lines.push('最近读取: ' + value.last_refresh_at)
  if (value.summary) lines.push(...summaryLines(value.summary))
  const accounts = Array.isArray(value.accounts) ? value.accounts : []
  if (accounts.length) {
    lines.push('可用账号:')
    for (const account of accounts) {
      let line = '- ' + (account.account_label || '?') + ' [' + account.account + ']'
      if (account.default) line += ' · 默认'
      line += account.loaded ? ' · 已加载' : ' · 未加载'
      if (account.loaded) {
        line += '（会话 ' + (account.sessions == null ? '?' : account.sessions)
          + ' / 消息 ' + (account.messages == null ? '?' : account.messages)
          + ' · 截至 ' + (account.data_as_of || '?') + '）'
      }
      line += ' · 最后活跃 ' + (account.last_active || '未知')
      if (account.last_error) line += ' · 错误: ' + account.last_error
      lines.push(line)
    }
  }
  if (value.last_error) lines.push('上次错误: ' + value.last_error)
  if (value.info) {
    const info = value.info
    lines.push(
      '运行环境: Python ' + (info.python || '?')
      + ' · sidecar ' + (info.sidecar_version || '?')
      + ' · 源码 ' + (info.sidecar_root || '?'),
    )
  }
  const cfg = value.config || {}
  lines.push(
    '配置: 自动刷新 ' + cfg.auto_refresh_seconds + 's'
    + ' · 单条正文上限 ' + cfg.max_message_chars + ' 字'
    + ' · 朋友圈 ' + (cfg.include_sns ? '开启' : '关闭'),
  )
  if (cfg.image_dir) lines.push('图片输出目录: ' + cfg.image_dir)
  return [{ type: 'text', text: lines.join('\n') }]
}

function renderSessions(_args, value) {
  if (!value || typeof value !== 'object') return [{ type: 'text', text: String(value) }]
  if (value.ok === false) return failure('读取会话失败', value)
  const lines = []
  if (value.warning) lines.push('注意: ' + value.warning)
  lines.push(
    '微信会话：匹配 ' + value.total + ' 个，本页 ' + value.count + ' 个（offset=' + value.offset + '）',
  )
  lines.push(sourcesLine(value))
  for (const session of value.sessions || []) {
    lines.push(
      '- ' + (session.name || '(未命名)') + ' [' + session.username + ']'
      + ' · ' + (session.is_group ? '群聊' : '单聊')
      + ' · 最后 ' + (session.last_time || '未知')
      + ' · 未读 ' + (session.unread_count == null ? '?' : session.unread_count)
      + ' · 消息 ' + (session.message_count == null ? '?' : session.message_count)
      + (value.multi_account ? ' · 账号 [' + (session.account || '?') + ']' : ''),
    )
  }
  if (value.has_more) {
    lines.push('还有更多会话，可用 offset=' + (value.offset + value.count) + ' 继续。')
  }
  return [{ type: 'text', text: lines.join('\n') }]
}

function messageLines(messages) {
  const lines = []
  for (const msg of messages || []) {
    const sender = msg.is_self ? '我' : (msg.sender || '未知发送人')
    const type = msg.type && msg.type !== '文本' ? ' [' + msg.type + ']' : ''
    const truncated = msg.text_truncated ? ' ……（原消息 ' + msg.text_length + ' 字，已截断）' : ''
    const forwarded = msg.forwarded_record
      ? '（转发聊天记录 ' + (msg.forwarded_record.count == null ? '?' : msg.forwarded_record.count)
        + ' 条，可用 wechat_record 展开）'
      : ''
    const imageHint = msg.type === '图片'
      ? '（用 wechat_image 读取）'
      : ''
    lines.push(
      '[' + msg.id + '] ' + (msg.time || '') + ' ' + sender + type + ': '
      + oneLine(msg.text) + truncated + forwarded + imageHint,
    )
  }
  return lines
}

function renderMessages(_args, value) {
  if (!value || typeof value !== 'object') return [{ type: 'text', text: String(value) }]
  if (value.ok === false) return failure('读取消息失败', value)
  const lines = []
  if (value.warning) lines.push('注意: ' + value.warning)
  const chat = value.chat || {}
  const windowLabel = {
    latest: '最近',
    since_id: 'since_id 之后',
    before_id: 'before_id 之前',
  }[value.window] || value.window
  lines.push(
    '会话：' + (chat.name || '(未命名)') + ' [' + chat.username + ']'
    + ' · ' + windowLabel + ' ' + value.count + ' 条 / 缓存 ' + value.total_cached + ' 条'
    + ' · ' + (value.has_more ? '还有更多' : '没有更多'),
  )
  lines.push(provenanceLine(value))
  if (value.next_before_id != null) {
    lines.push('更早消息可用 before_id=' + value.next_before_id + ' 继续。')
  }
  if (value.next_since_id != null) {
    lines.push('后续增量可用 since_id=' + value.next_since_id + '。')
  }
  lines.push(...messageLines(value.messages))
  return [{ type: 'text', text: lines.join('\n') }]
}

function renderRecord(_args, value) {
  if (!value || typeof value !== 'object') return [{ type: 'text', text: String(value) }]
  if (value.ok === false) return failure('展开转发聊天记录失败', value)
  const lines = []
  if (value.warning) lines.push('注意: ' + value.warning)
  const record = value.record || {}
  lines.push(
    '转发聊天记录：' + (record.title || '(无标题)')
    + ' · 共 ' + (record.total == null ? '?' : record.total) + ' 条记录项'
    + ' · 本页 ' + value.count + ' 条（offset=' + value.offset + '）',
  )
  const chat = value.chat || {}
  const message = value.message || {}
  lines.push(
    '会话：' + (chat.name || '(未命名)') + ' [' + chat.username + ']'
    + ' · 消息 [' + (message.id == null ? '?' : message.id) + '] '
    + (message.time || '') + ' ' + (message.sender || '未知发送人'),
  )
  lines.push(provenanceLine(value))
  if ((value.items || []).some((item) => item.type === '图片')) {
    lines.push('图片项可用 wechat_image 读取（item=记录项 #序号）。')
  }
  for (const item of value.items || []) {
    const type = item.type === '文本' ? '' : ' [' + (item.type || '?') + ']'
    const knownText = item.type === '文本' || (item.type && item.text !== '[' + item.type + ']')
    const body = knownText && item.text ? ': ' + oneLine(item.text) : ''
    const truncated = item.text_truncated
      ? ' ……（原文 ' + item.text_length + ' 字，已截断）'
      : ''
    lines.push(
      '- #' + item.index + ' ' + (item.time || '') + ' ' + (item.sender || '未知发送人')
      + type + body + truncated,
    )
  }
  if (value.has_more) {
    lines.push('更多记录项可用 offset=' + (value.offset + value.count) + ' 继续。')
  }
  return [{ type: 'text', text: lines.join('\n') }]
}

function renderImage(_args, value) {
  if (!value || typeof value !== 'object') return [{ type: 'text', text: String(value) }]
  if (value.ok === false) return failure('读取图片失败', value)
  const lines = []
  if (value.warning) lines.push('注意: ' + value.warning)
  const kind = value.kind === 'record_image' ? '转发聊天记录图片' : '图片消息'
  lines.push(
    '已解密' + kind + (value.item != null ? '（记录项 #' + value.item + '）' : '')
    + '：' + (value.format || '?') + ' · ' + (value.size == null ? '?' : value.size) + ' 字节',
  )
  const chat = value.chat || {}
  const message = value.message || {}
  lines.push(
    '会话：' + (chat.name || '(未命名)') + ' [' + chat.username + ']'
    + ' · 消息 [' + (message.id == null ? '?' : message.id) + '] '
    + (message.time || '') + ' ' + (message.sender || '未知发送人'),
  )
  lines.push(provenanceLine(value))
  lines.push('文件: ' + (value.path || '?'))
  lines.push('查看图片请用 read_image 读取上面的路径。')
  return [{ type: 'text', text: lines.join('\n') }]
}

function renderSearch(_args, value) {
  if (!value || typeof value !== 'object') return [{ type: 'text', text: String(value) }]
  if (value.ok === false) return failure('搜索消息失败', value)
  const lines = []
  if (value.warning) lines.push('注意: ' + value.warning)
  lines.push(
    '搜索“' + value.query + '”：共 ' + value.total + ' 条匹配，本页 ' + value.count
    + ' 条（offset=' + value.offset + '）',
  )
  lines.push(sourcesLine(value))
  for (const match of value.matches || []) {
    const sender = match.is_self ? '我' : (match.sender || '未知发送人')
    const type = match.type && match.type !== '文本' ? ' [' + match.type + ']' : ''
    const truncated = match.text_truncated ? ' ……（原消息 ' + match.text_length + ' 字，已截断）' : ''
    lines.push(
      '- [' + (match.chat || '') + ' | ' + (match.chat_username || '') + '] '
      + (value.multi_account ? '· 账号 [' + (match.account || '?') + '] ' : '')
      + (match.time || '') + ' ' + sender + type + ' (id ' + match.id + '): '
      + oneLine(match.text) + truncated,
    )
  }
  if (value.has_more) {
    lines.push('还有更多匹配，可用 offset=' + (value.offset + value.count) + ' 继续。')
  }
  return [{ type: 'text', text: lines.join('\n') }]
}

function renderRefresh(_args, value) {
  if (!value || typeof value !== 'object') return [{ type: 'text', text: String(value) }]
  if (value.ok === false) return failure('刷新微信数据失败', value)
  const results = Array.isArray(value.results) ? value.results : []
  const okCount = results.filter((item) => item && item.ok).length
  const lines = ['已重新读取 ' + okCount + '/' + results.length + ' 个微信账号']
  for (const result of results) {
    if (!result || typeof result !== 'object') continue
    if (result.ok) {
      const summary = result.summary || {}
      lines.push(
        '- 账号 ' + (result.account_label || '?') + ' [' + (result.account || '?') + ']'
        + '：会话 ' + (summary.sessions == null ? '?' : summary.sessions)
        + ' · 消息 ' + (summary.messages == null ? '?' : summary.messages)
        + ' · 解密库 ' + (summary.decrypted == null ? '?' : summary.decrypted)
        + ' · 耗时 ' + (Number(summary.elapsed_ms || 0) / 1000).toFixed(1) + 's'
        + ' · 截至 ' + (result.data_as_of || '?'),
      )
      if (summary.temp_removed === false) {
        lines.push('  - 明文清理失败: 请检查系统临时目录中的 carlens_wechat_* 并手动清理')
      }
      if (Array.isArray(summary.warnings) && summary.warnings.length) {
        lines.push('  - 警告: ' + summary.warnings.join('; '))
      }
    } else {
      lines.push(
        '- 账号 ' + (result.account_label || '?') + ' [' + (result.account || '?') + ']'
        + '：刷新失败 — ' + (result.error || '未知错误'),
      )
    }
  }
  return [{ type: 'text', text: lines.join('\n') }]
}

function renderSns(_args, value) {
  if (!value || typeof value !== 'object') return [{ type: 'text', text: String(value) }]
  if (value.ok === false) return failure('读取朋友圈失败', value)
  const lines = []
  if (value.warning) lines.push('注意: ' + value.warning)
  lines.push(
    '朋友圈：共 ' + value.total + ' 条，本页 ' + value.count + ' 条（offset=' + value.offset + '）',
  )
  lines.push(sourcesLine(value))
  for (const feed of value.feeds || []) {
    lines.push(
      '- ' + (feed.time_str || '') + ' ' + (feed.nickname || feed.username || '未知')
      + '：' + oneLine(feed.content)
      + (feed.location ? ' · 位置 ' + JSON.stringify(feed.location) : '')
      + ' · 赞 ' + (feed.like_count || 0) + ' / 评论 ' + (feed.comment_count || 0)
      + (value.multi_account ? ' · 账号 [' + (feed.account || '?') + ']' : ''),
    )
  }
  if (value.has_more) {
    lines.push('还有更多朋友圈，可用 offset=' + (value.offset + value.count) + ' 继续。')
  }
  return [{ type: 'text', text: lines.join('\n') }]
}

// ---------------------------------------------------------------------------
// Plugin entry
// ---------------------------------------------------------------------------

export function apply(ctx, rawConfig) {
  const config = normalizeConfig(rawConfig)
  const manager = new WeChatManager(config)

  ctx.effect(() => () => manager.dispose())

  async function run(toolName, op, args, params) {
    try {
      const result = await manager.call(op, params)
      return lossless(result)
    } catch (error) {
      const out = {
        ok: false,
        error: error && error.message ? error.message : String(error),
      }
      if (error && error.code) out.code = String(error.code)
      return out
    }
  }

  ctx.tools.register(defineTool({
    name: 'wechat_status',
    description:
      '检查本机微信只读读取组件的状态：微信进程是否在运行、默认账号的数据是否已加载、'
      + '最近一次读取时间与错误、缓存计数，以及本机所有可用账号。'
      + '首次调用（或缓存过期时）会把默认账号加载到本机内存，不会把全部消息发给模型；'
      + '传 load=false 可只查看状态。',
    parameters: STATUS_PARAMS,
    output: { schema: OUT, render: renderStatus },
    async execute(args) {
      return run('wechat_status', 'status', args, { load: !(args && args.load === false) })
    },
  }))

  ctx.tools.register(defineTool({
    name: 'wechat_sessions',
    description:
      '列出本机各微信账号的会话（默认跨全部账号，按最后活跃时间倒序），默认只返回最近 10 个；'
      + '支持按名称/用户名筛选、按群聊/单聊过滤和分页。每条带 account；'
      + '读消息或搜索时把这个 account 传给对应工具。'
      + '用户还没指定会话时不要一次列出全部：先按 query 筛选，或只取少量（建议 limit≤8），'
      + '再把候选交给 ask_user_question 让用户手动选；用户选定后才调用 wechat_messages。',
    parameters: SESSIONS_PARAMS,
    output: { schema: OUT, render: renderSessions },
    async execute(args) {
      const a = args || {}
      return run('wechat_sessions', 'sessions', a, {
        account: a.account,
        query: a.query,
        kind: a.kind,
        limit: a.limit,
        offset: a.offset,
      })
    },
  }))

  ctx.tools.register(defineTool({
    name: 'wechat_messages',
    description:
      '读取某个本机微信会话的消息（只读）。chat 必须是用户明确指定、'
      + '或用户从候选中刚刚手动选中的会话；不要替用户猜，也不要在一次调用里读多个会话。'
      + 'account 传会话结果里的 account；省略时只在最近活跃账号中查找，'
      + '跨账号请先用 wechat_sessions 确认。'
      + '默认返回最近 limit 条，按时间正序；'
      + '用 since_id 增量读取新消息（id 大于它），用 before_id 向前翻更早消息，二者不能同时使用。'
      + '每条包含 id、时间、发送人、是否本人、消息类型和正文；'
      + '超长正文默认按配置截断，可用 max_chars 临时指定上限。'
      + '应用消息里的转发聊天记录会提示条数，需要正文时用 wechat_record 展开；'
      + '图片消息可用 wechat_image 解密查看。',
    parameters: MESSAGES_PARAMS,
    output: { schema: OUT, render: renderMessages },
    async execute(args) {
      const a = args || {}
      return run('wechat_messages', 'messages', a, {
        account: a.account,
        chat: a.chat,
        limit: a.limit,
        since_id: a.since_id,
        before_id: a.before_id,
        max_chars: a.max_chars,
      })
    },
  }))

  ctx.tools.register(defineTool({
    name: 'wechat_record',
    description:
      '展开一条微信转发聊天记录（应用消息里的“群聊的聊天记录”）。'
      + '参数来自 wechat_messages：account、chat（username）和那条消息的 id。'
      + '返回记录项里的文本、图片占位、发送人和时间；'
      + '默认只返回前 20 条记录项，可用 offset/limit 翻页。'
      + '除非用户明确要看，否则不要主动展开所有转发记录。',
    parameters: RECORD_PARAMS,
    output: { schema: OUT, render: renderRecord },
    async execute(args) {
      const a = args || {}
      return run('wechat_record', 'record', a, {
        account: a.account,
        chat: a.chat,
        message_id: a.message_id,
        offset: a.offset,
        limit: a.limit,
        max_chars: a.max_chars,
      })
    },
  }))

  ctx.tools.register(defineTool({
    name: 'wechat_image',
    description:
      '读取并解密一条微信图片消息，或转发聊天记录里指定序号的图片，'
      + '把图片保存到本地图片目录并返回文件路径。'
      + '普通图片消息传 message_id；转发聊天记录还要传 item（wechat_record 里的记录项 #序号）。'
      + '返回的路径可用 read_image 查看。'
      + '微信只在查看图片时把图片 AES 密钥放进内存；'
      + '如果提示找不到密钥，请先在微信里点开一张图片（最好就是这条聊天记录里的图片）后重试。',
    parameters: IMAGE_PARAMS,
    output: { schema: OUT, render: renderImage },
    async execute(args) {
      const a = args || {}
      return run('wechat_image', 'image', a, {
        account: a.account,
        chat: a.chat,
        message_id: a.message_id,
        item: a.item,
      })
    },
  }))

  ctx.tools.register(defineTool({
    name: 'wechat_search',
    description:
      '在本机已缓存的微信消息正文中按普通字符串搜索（大小写不敏感，非正则），'
      + '默认跨全部账号搜索，可按账号或会话限定，结果按时间倒序分页。'
      + '只有用户明确要求全局搜索时才省略 chat；'
      + '默认 limit=10，不要一次返回大量匹配；先用结果让用户选定会话或消息，再读上下文。'
      + '匹配正文默认截断，可用 max_chars 临时指定上限。',
    parameters: SEARCH_PARAMS,
    output: { schema: OUT, render: renderSearch },
    async execute(args) {
      const a = args || {}
      return run('wechat_search', 'search', a, {
        account: a.account,
        query: a.query,
        chat: a.chat,
        limit: a.limit,
        offset: a.offset,
        max_chars: a.max_chars,
      })
    },
  }))

  ctx.tools.register(defineTool({
    name: 'wechat_refresh',
    description:
      '立即重新读取本机微信（默认刷新全部本机账号）：重新提取数据库密钥、解密并解析消息，'
      + '然后更新插件缓存。'
      + '只刷新本地缓存，不把消息正文发给模型；只读操作，明文临时副本解析后删除；通常耗时数秒。',
    parameters: REFRESH_PARAMS,
    output: { schema: OUT, render: renderRefresh },
    async execute(args) {
      const a = args || {}
      return run('wechat_refresh', 'refresh', a, { account: a.account })
    },
  }))

  if (config.includeSns) {
    ctx.tools.register(defineTool({
      name: 'wechat_sns',
      description:
        '读取本机当前登录微信的朋友圈动态（只读），按时间倒序分页。'
        + '需要插件配置 includeSns=true；正文默认截断，可用 max_chars 临时指定上限。',
      parameters: SNS_PARAMS,
      output: { schema: OUT, render: renderSns },
      async execute(args) {
        const a = args || {}
        return run('wechat_sns', 'sns', a, {
          account: a.account,
          limit: a.limit,
          offset: a.offset,
          max_chars: a.max_chars,
        })
      },
    }))
  }

  const skill = loadSkillDefinition()
  if (
    skill
    && typeof ctx.inject === 'function'
  ) {
    ctx.inject(['skills'], (sctx) => {
      if (!sctx.skills || typeof sctx.skills.register !== 'function') return
      try {
        sctx.skills.register(skill)
      } catch (error) {
        ctx.logger?.warn?.('[dsh-wechat] 注册 skill 失败: ' + (error?.message || error))
      }
    })
  }
}
