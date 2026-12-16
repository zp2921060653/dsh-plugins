// Live smoke test for the plugin's worker bridge. Needs this PC's WeChat to be
// signed in. Prints only counts, ids, and status, never message bodies.

import assert from 'node:assert/strict'
import { WeChatManager, normalizeConfig } from '../lib/wechat-manager.js'

const manager = new WeChatManager(normalizeConfig({ maxMessageChars: 200 }))

try {
  const status = await manager.call('status', { load: true })
  assert.equal(status.ok, true)
  if (!status.loaded) {
    throw new Error('WeChat data did not load: ' + (status.last_error || 'unknown error'))
  }
  console.log(
    'status ok: default sessions=%d messages=%d sns=%d accounts=%d',
    status.summary.sessions,
    status.summary.messages,
    status.summary.sns_feeds,
    status.accounts.length,
  )

  const sessions = await manager.call('sessions', { limit: 5 })
  assert.equal(sessions.ok, true)
  assert.ok(sessions.total >= 1)
  console.log(
    'sessions ok: total=%d page=%d accounts=%d',
    sessions.total,
    sessions.count,
    sessions.sources.length,
  )

  const chat = sessions.sessions.find((item) => item.message_count > 0) || sessions.sessions[0]
  assert.ok(chat.account)
  const messages = await manager.call('messages', {
    account: chat.account,
    chat: chat.username,
    limit: 3,
  })
  assert.equal(messages.ok, true)
  assert.ok(messages.total_cached >= 1)
  console.log(
    'messages ok: chat=%s cached=%d page=%d has_more=%s',
    chat.username,
    messages.total_cached,
    messages.count,
    messages.has_more,
  )
  assert.ok(messages.next_since_id != null)

  const capped = await manager.call('messages', {
    account: chat.account,
    chat: chat.username,
    limit: 20,
    max_chars: 100,
  })
  assert.equal(capped.ok, true)
  const cappedHits = capped.messages.filter((item) => item.text_truncated)
  for (const item of cappedHits) {
    assert.ok(item.text.endsWith('…[已截断]'))
    assert.ok(item.text_length > 100)
    assert.equal(typeof item.text_length, 'number')
  }
  console.log('max_chars override ok: truncated=%d', cappedHits.length)

  if (messages.has_more && messages.next_before_id != null) {
    const older = await manager.call('messages', {
      account: chat.account,
      chat: chat.username,
      before_id: messages.next_before_id,
      limit: 3,
    })
    assert.equal(older.ok, true)
    assert.ok(older.count >= 1)
    console.log('before_id ok: page=%d', older.count)
  }

  let checkedKind = false
  try {
    await manager.call('sessions', { kind: 'bogus' })
  } catch (error) {
    assert.equal(error.code, 'bad_request')
    checkedKind = true
  }
  assert.equal(checkedKind, true)
  console.log('invalid kind rejected ok')

  const sample = messages.messages.find((item) => item.text && item.text.length >= 2)
  if (sample) {
    const found = await manager.call('search', {
      query: sample.text.slice(0, 2),
      account: chat.account,
      chat: chat.username,
      limit: 3,
    })
    assert.equal(found.ok, true)
    assert.ok(found.total >= 1)
    console.log('search ok: matches=%d', found.total)
  }

  try {
    await manager.call('sns', { limit: 1 })
  } catch (error) {
    assert.equal(error.code, 'sns_disabled')
    console.log('sns disabled by default ok')
  }

  const refreshed = await manager.call('refresh', {})
  assert.equal(refreshed.ok, true)
  assert.ok(Array.isArray(refreshed.results) && refreshed.results.length >= 1)
  console.log(
    'refresh ok: accounts=%d first=%s',
    refreshed.results.length,
    refreshed.results[0].account_label,
  )
  console.log('SMOKE OK')
} finally {
  manager.dispose()
}
