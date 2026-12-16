// Checks the tool schemas DSH receives without touching WeChat.

import assert from 'node:assert/strict'
import { apply } from '../index.js'

const captured = []
const capturedSkills = []
const cleanups = []
const ctx = {
  tools: {
    register(definition) {
      captured.push(definition)
    },
  },
  effect(factory) {
    const cleanup = factory()
    if (typeof cleanup === 'function') cleanups.push(cleanup)
  },
  inject(names, callback) {
    if (names.includes('skills')) {
      callback({
        skills: {
          register(definition) {
            capturedSkills.push(definition)
          },
        },
      })
    }
  },
}

apply(ctx, {})

const names = captured.map((tool) => tool.name)
assert.deepEqual(names, [
  'wechat_status',
  'wechat_sessions',
  'wechat_messages',
  'wechat_record',
  'wechat_image',
  'wechat_search',
  'wechat_refresh',
])

for (const tool of captured) {
  assert.equal(typeof tool.description, 'string')
  assert.ok(tool.description.length > 10)
  assert.equal(tool.parameters.type, 'object')
  assert.equal(tool.parameters.properties && typeof tool.parameters.properties, 'object')
  assert.ok(!JSON.stringify(tool.parameters).includes('"enum"'), 'enum is rejected by providers')
  assert.equal(typeof tool.execute, 'function')
  assert.equal(tool.output.schema.type, 'object')
  assert.equal(typeof tool.output.render, 'function')
}
assert.deepEqual(captured.find((tool) => tool.name === 'wechat_messages').parameters.required, ['chat'])
assert.deepEqual(captured.find((tool) => tool.name === 'wechat_record').parameters.required, [
  'chat',
  'message_id',
])
assert.deepEqual(captured.find((tool) => tool.name === 'wechat_image').parameters.required, [
  'chat',
  'message_id',
])
assert.deepEqual(captured.find((tool) => tool.name === 'wechat_search').parameters.required, ['query'])

assert.match(captured.find((tool) => tool.name === 'wechat_status').description, /不会把全部消息发给模型/)
assert.match(captured.find((tool) => tool.name === 'wechat_sessions').description, /不要一次列出全部/)
assert.match(captured.find((tool) => tool.name === 'wechat_messages').description, /不要替用户猜/)
assert.match(
  captured.find((tool) => tool.name === 'wechat_sessions').parameters.properties.limit.description,
  /默认 10/,
)
assert.match(
  captured.find((tool) => tool.name === 'wechat_search').parameters.properties.limit.description,
  /默认 10/,
)
assert.equal(capturedSkills.length, 1)
assert.equal(capturedSkills[0].name, 'wechat-selected-chat')
assert.match(capturedSkills[0].content, /ask_user_question/)
assert.match(capturedSkills[0].content, /wechat_messages/)

for (const name of [
  'wechat_sessions',
  'wechat_messages',
  'wechat_record',
  'wechat_image',
  'wechat_search',
  'wechat_refresh',
]) {
  const tool = captured.find((item) => item.name === name)
  assert.equal(typeof tool.parameters.properties.account, 'object', name + ' needs account')
}

const messagesTool = captured.find((tool) => tool.name === 'wechat_messages')
const messagesText = messagesTool.output.render({}, {
  ok: true,
  chat: { name: '测试会话', username: 'test_user', account: 'wxid_xequ8i4dhe6z22_d780' },
  window: 'latest',
  count: 1,
  total_cached: 1,
  has_more: false,
  next_before_id: null,
  next_since_id: 7,
  messages: [{
    id: 7,
    time: '2026-01-01 00:00:00',
    sender: '测试发送人',
    is_self: false,
    type: '文本',
    text: '合成测试消息',
    forwarded_record: { title: '群聊的聊天记录', count: 3 },
  }],
  data_as_of: '2026-01-01 00:00:01',
  account: 'wxid_xequ8i4dhe6z22_d780',
  account_label: 'wxid_x***22',
})[0].text
assert.match(
  messagesText,
  /数据: 截至 2026-01-01 00:00:01 · 账号 wxid_x\*\*\*22 \[wxid_xequ8i4dhe6z22_d780\]/,
)
assert.match(messagesText, /后续增量可用 since_id=7/)
assert.match(messagesText, /合成测试消息/)
assert.match(messagesText, /转发聊天记录 3 条，可用 wechat_record 展开/)

const sessionsTool = captured.find((tool) => tool.name === 'wechat_sessions')
const sessionsText = sessionsTool.output.render({}, {
  ok: true,
  total: 1,
  count: 1,
  offset: 0,
  has_more: false,
  multi_account: true,
  sources: [
    { account: 'acct-a', account_label: 'wxid_a***22', data_as_of: '2026-01-01 00:00:01' },
    { account: 'acct-b', account_label: 'wxid_b***22', data_as_of: '2026-01-01 00:00:02' },
  ],
  sessions: [{
    name: '测试会话',
    username: 'test_user',
    is_group: false,
    last_time: '2026-01-01 00:00:00',
    unread_count: 0,
    message_count: 1,
    account: 'acct-b',
  }],
})[0].text
assert.match(sessionsText, /数据来源: wxid_a\*\*\*22 \[acct-a\]/)
assert.match(sessionsText, /账号 \[acct-b\]/)

const recordTool = captured.find((tool) => tool.name === 'wechat_record')
const recordText = recordTool.output.render({}, {
  ok: true,
  chat: { name: '测试会话', username: 'test_user' },
  message: { id: 206, time: '2026-01-01 00:00:00', sender: '测试发送人', type: '应用消息' },
  record: { title: '群聊的聊天记录', total: 2, declared_count: 2 },
  count: 2,
  offset: 0,
  has_more: false,
  items: [
    { index: 1, datatype: 2, type: '图片', text: '[图片]', sender: '甲', time: '2026-01-01 00:00:00' },
    { index: 2, datatype: 1, type: '文本', text: '合成记录文本', sender: '甲', time: '2026-01-01 00:00:01' },
  ],
  data_as_of: '2026-01-01 00:00:02',
  account: 'acct-a',
  account_label: 'wxid_a***22',
})[0].text
assert.match(recordText, /转发聊天记录：群聊的聊天记录/)
assert.match(recordText, /#1 2026-01-01 00:00:00 甲 \[图片\]/)
assert.match(recordText, /合成记录文本/)
assert.match(recordText, /账号 wxid_a\*\*\*22 \[acct-a\]/)
assert.match(recordText, /图片项可用 wechat_image 读取/)

const imageTool = captured.find((tool) => tool.name === 'wechat_image')
const imageText = imageTool.output.render({}, {
  ok: true,
  kind: 'record_image',
  item: 1,
  path: 'C:/tmp/wechat-images/acct-a/test/206/item-1.jpg',
  format: 'jpeg',
  media_type: 'image/jpeg',
  size: 12345,
  chat: { name: '测试会话', username: 'test_user' },
  message: { id: 206, time: '2026-01-01 00:00:00', sender: '测试发送人', type: '应用消息' },
  data_as_of: '2026-01-01 00:00:02',
  account: 'acct-a',
  account_label: 'wxid_a***22',
})[0].text
assert.match(imageText, /已解密转发聊天记录图片（记录项 #1）：jpeg/)
assert.match(imageText, /read_image/)
assert.match(imageText, /item-1\.jpg/)
assert.match(imageText, /账号 wxid_a\*\*\*22 \[acct-a\]/)

const refreshTool = captured.find((tool) => tool.name === 'wechat_refresh')
const refreshText = refreshTool.output.render({}, {
  ok: true,
  results: [{
    ok: true,
    account: 'acct-a',
    account_label: 'wxid_a***22',
    data_as_of: '2026-01-01 00:00:01',
    summary: {
      sessions: 1,
      messages: 2,
      decrypted: 1,
      elapsed_ms: 100,
      temp_removed: true,
      warnings: [],
    },
  }],
})[0].text
assert.match(refreshText, /已重新读取 1\/1 个微信账号/)
assert.match(refreshText, /账号 wxid_a\*\*\*22 \[acct-a\]/)

const statusTool = captured.find((tool) => tool.name === 'wechat_status')
const statusText = statusTool.output.render({}, {
  ok: true,
  loaded: true,
  stale: false,
  last_refresh_at: '2026-01-01 00:00:01',
  wechat: { running: true, pids: [1] },
  summary: {
    sessions: 1,
    groups: 0,
    singles: 1,
    messages: 1,
    keys_found: 1,
    keys_total: 1,
    decrypted: 1,
    message_tables: 1,
    elapsed_ms: 100,
    temp_removed: false,
    warnings: [],
  },
  accounts: [{
    account: 'wxid_xequ8i4dhe6z22_d780',
    account_label: 'wxid_x***22',
    last_active: '2026-01-01 00:00:00',
    default: true,
    loaded: true,
    data_as_of: '2026-01-01 00:00:01',
    last_error: null,
    sessions: 1,
    messages: 1,
  }],
  info: { python: '3.x', sidecar_version: 'test', sidecar_root: 'test' },
  config: { auto_refresh_seconds: 60, max_message_chars: 6000, include_sns: false },
})[0].text
assert.match(statusText, /明文清理失败/)
assert.match(statusText, /可用账号:/)
assert.match(statusText, /wxid_x\*\*\*22 \[wxid_xequ8i4dhe6z22_d780\]/)

for (const cleanup of cleanups) cleanup()
console.log('SCHEMA OK:', names.join(', '))
