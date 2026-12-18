import assert from 'node:assert/strict'
import { existsSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { createServer } from 'node:http'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'

const dir = resolve(import.meta.dirname, '..')
const pkg = JSON.parse(readFileSync(join(dir, 'package.json'), 'utf8'))
assert.equal(pkg.name, 'dsh-artex')
assert.equal(pkg.dsh.bundle.patch, './cordis.patch.yml')
assert.equal(pkg.engines.dsh, '^0.3.0-rc.4')
for (const f of ['icon.svg', 'docs/DETAIL.md', 'docs/DETAIL.zh.md', 'docs/preview.svg',
  'bin/artex-mcp-server.exe', 'vendor/artex/LICENSE', 'vendor/artex/SOURCE.md']) {
  assert.ok(existsSync(join(dir, f)), `missing ${f}`)
}
const en = JSON.parse(readFileSync(join(dir, 'locale/en.json'), 'utf8')).meta
const zh = JSON.parse(readFileSync(join(dir, 'locale/zh.json'), 'utf8')).meta
assert.equal(en.detail, 'docs/DETAIL.md')
assert.equal(zh.detail, 'docs/DETAIL.zh.md')
assert.match(en.description, /ARTEX/)
assert.match(zh.description, /ARTEX/)

const mod = await import(pathToFileURL(join(dir, 'index.js')).href)
assert.equal(mod.name, 'artex-bridge')
assert.deepEqual(mod.inject, ['mcpManager', 'tools'])
assert.equal(mod.normalizeArtexUrl('http://127.0.0.1:8787/'), 'http://127.0.0.1:8787')
assert.equal(mod.normalizeArtexUrl('http://localhost:8787'), 'http://localhost:8787')
assert.equal(mod.normalizeArtexUrl('http://[::1]:8787'), 'http://[::1]:8787')
assert.equal(mod.normalizeArtexUrl('https://example.test/artex///'), 'https://example.test/artex')
assert.throws(() => mod.normalizeArtexUrl('ftp://example.test'), /http:\/\/ or https:\/\//)
assert.throws(() => mod.normalizeArtexUrl('http://user:pass@example.test'), /must not embed credentials/)
assert.throws(() => mod.normalizeArtexUrl('http://example.test/?token=x'), /without a query string or fragment/)
assert.throws(() => mod.normalizeArtexUrl('http://artex.lan:8787'), /must use https:\/\/ for a non-loopback host/)

const SECRET = 'unit-secret-token-DO-NOT-PRINT'
let expectedToken = SECRET
let mockStatus = { state: 'connected', toolCount: 10, connectedAt: Date.now() }
const server = createServer((req, res) => {
  const reply = (status, body) => {
    res.writeHead(status, { 'content-type': 'application/json' })
    res.end(JSON.stringify(body))
  }
  if (req.url === '/api/health') {
    reply(200, {
      ok: true,
      version: '0.7.2',
      build: { commit: '1418228fc374b9df6bcb2fa1dded695571bf7ceb' },
    })
    return
  }
  if (req.url === '/api/tasks') {
    if (req.headers.authorization !== `Bearer ${expectedToken}`) {
      reply(401, { error: 'unauthorized' })
      return
    }
    reply(200, { active: '1', tasks: [{ id: '1', name: 'mock task' }] })
    return
  }
  reply(404, { error: 'not found' })
})
await new Promise((resolveListen) => server.listen(0, '127.0.0.1', resolveListen))
const port = server.address().port
const baseUrl = `http://127.0.0.1:${port}`
const work = mkdtempSync(join(tmpdir(), 'dsh-artex-unit-'))
const tokenPath = join(work, 'local-auth.json')
writeFileSync(tokenPath, JSON.stringify({ token: SECRET, password: 'unused' }))

try {
  let registration
  let statusTool
  const ctx = {
    mcpManager: {
      register(name, entry) {
        registration = { name, entry }
        return () => {}
      },
      list() {
        return [{ name: 'artex', configured: true, status: mockStatus }]
      },
    },
    tools: {
      register(definition) {
        assert.equal(definition.name, 'artex_status')
        statusTool = definition
        return () => {}
      },
    },
  }

  const dataDir = join(work, 'data')
  const previousEnvToken = process.env.ARTEX_TOKEN
  delete process.env.ARTEX_TOKEN
  mod.apply(ctx, {
    artexUrl: baseUrl,
    tokenEnv: '',
    tokenFile: tokenPath,
    dataDir,
  })
  if (previousEnvToken !== undefined) process.env.ARTEX_TOKEN = previousEnvToken

  assert.equal(registration.name, 'artex')
  assert.equal(registration.entry.transport, 'stdio')
  assert.equal(registration.entry.command, join(dir, 'bin/artex-mcp-server.exe'))
  assert.deepEqual(registration.entry.args, [])
  assert.equal(registration.entry.env.ARTEX_URL, baseUrl)
  assert.equal(registration.entry.env.ARTEX_TOKEN, SECRET)
  assert.equal(registration.entry.toolLoading, 'eager')
  assert.equal(registration.entry.toolCallTimeoutMs, 60_000)
  assert.equal(registration.entry.startupTimeoutMs, 30_000)
  assert.equal(registration.entry.cwd, dataDir)
  assert.ok(existsSync(dataDir))

  assert.deepEqual(statusTool.parameters, { type: 'object', properties: {} })
  const readyText = await statusTool.execute({}, {})
  assert.match(readyText, /MCP server "artex": connected \(10 tools offered\)/)
  assert.match(readyText, /ARTEX API: reachable — version 0\.7\.2, commit 1418228fc374/)
  assert.match(readyText, /Auth: accepted via file .*local-auth\.json \(1 task\(s\) visible\)/)
  assert.match(readyText, /Ready\. Use mcp__artex__artex_health, mcp__artex__artex_list_tasks/)
  assert.match(readyText, /Safety: MCP tools do not approve target-gate or command-intercept requests/)
  assert.ok(!readyText.includes(SECRET), 'status must never print the token')
  assert.deepEqual(statusTool.output.render({}, readyText), [{ type: 'text', text: readyText }])

  // A rejected token gets a concrete recovery instruction.
  expectedToken = 'some-other-token'
  const rejectedText = await statusTool.execute({}, {})
  assert.match(rejectedText, /Auth: rejected \(HTTP 401\)/)
  assert.match(rejectedText, /Next: configure a valid ARTEX operator token/)
  assert.ok(!rejectedText.includes(SECRET))

  // No token at all is allowed at activation, but status says so.
  mod.apply(ctx, { artexUrl: baseUrl, tokenEnv: '', tokenFile: '', dataDir })
  assert.equal(registration.entry.env.ARTEX_TOKEN, undefined)
  expectedToken = SECRET
  const missingTokenText = await statusTool.execute({}, {})
  assert.match(missingTokenText, /Auth: not configured/)
  assert.match(missingTokenText, /Next: configure a valid ARTEX operator token/)

  // Environment token and on-demand guidance.
  process.env.DSH_ARTEX_UNIT_TOKEN = SECRET
  mod.apply(ctx, { artexUrl: baseUrl, tokenEnv: 'DSH_ARTEX_UNIT_TOKEN', toolLoading: 'on-demand', dataDir })
  delete process.env.DSH_ARTEX_UNIT_TOKEN
  assert.equal(registration.entry.env.ARTEX_TOKEN, SECRET)
  assert.equal(registration.entry.toolLoading, 'on-demand')
  const onDemandText = await statusTool.execute({}, {})
  assert.match(onDemandText, /Auth: accepted via environment variable DSH_ARTEX_UNIT_TOKEN/)
  assert.match(onDemandText, /Ready\. Load tools with mcp__artex__load_tools/)

  // MCP server failure state must not print "Ready".
  mockStatus = { state: 'failed', reason: 'gave-up', lastError: 'spawn failed' }
  const failedText = await statusTool.execute({}, {})
  assert.match(failedText, /MCP server "artex": failed \(last error: spawn failed\)/)
  assert.match(failedText, /disable and re-enable the ARTEX plugin/)
  assert.doesNotMatch(failedText, /Ready\./)

  // A stopped listener is reported as unreachable with a start hint.
  const closed = createServer(() => {})
  await new Promise((resolveListen) => closed.listen(0, '127.0.0.1', resolveListen))
  const closedPort = closed.address().port
  await new Promise((resolveClose) => closed.close(resolveClose))
  mockStatus = { state: 'connected', toolCount: 10, connectedAt: Date.now() }
  expectedToken = SECRET
  mod.apply(ctx, { artexUrl: `http://127.0.0.1:${closedPort}`, tokenEnv: '', tokenFile: tokenPath, dataDir })
  const downText = await statusTool.execute({}, {})
  assert.match(downText, /ARTEX API: unreachable/)
  assert.match(downText, /Start the ARTEX server/)
  assert.doesNotMatch(downText, /Ready\./)

  // Validation errors from bad config make sense before anything starts.
  assert.throws(() => mod.apply(ctx, { artexUrl: baseUrl, toolLoading: 'later', dataDir }), /toolLoading/)
  assert.throws(() => mod.apply(ctx, { artexUrl: baseUrl, tokenEnv: '', tokenFile: join(work, 'missing.json'), dataDir }), /tokenFile was not found/)
  writeFileSync(join(work, 'not-token.json'), '{"password":"no-token-field"}')
  assert.throws(() => mod.apply(ctx, { artexUrl: baseUrl, tokenEnv: '', tokenFile: join(work, 'not-token.json'), dataDir }), /contains no token/)
  assert.throws(() => mod.apply(ctx, { artexUrl: baseUrl, mcpServerPath: join(work, 'missing.exe'), dataDir }), /executable not found/)
  console.log('dsh-artex unit checks passed')
} finally {
  await new Promise((resolveClose) => server.close(resolveClose))
  rmSync(work, { recursive: true, force: true })
}
