import assert from 'node:assert/strict'
import { existsSync, mkdtempSync, readFileSync, rmSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join, resolve } from 'node:path'
import { pathToFileURL } from 'node:url'

const dir = resolve(import.meta.dirname, '..')
const pkg = JSON.parse(readFileSync(join(dir, 'package.json'), 'utf8'))
assert.equal(pkg.name, 'dsh-borer')
assert.equal(pkg.dsh.bundle.patch, './cordis.patch.yml')
assert.equal(pkg.engines.dsh, '^0.3.0-rc.3')
JSON.parse(readFileSync(join(dir, 'locale/en.json'), 'utf8'))
JSON.parse(readFileSync(join(dir, 'locale/zh.json'), 'utf8'))
assert.ok(existsSync(join(dir, 'icon.svg')))
assert.ok(existsSync(join(dir, 'docs/DETAIL.md')))
assert.ok(existsSync(join(dir, 'docs/DETAIL.zh.md')))
assert.ok(existsSync(join(dir, 'docs/preview.svg')))
assert.ok(existsSync(join(dir, 'bin/borer.exe')))
assert.ok(existsSync(join(dir, 'vendor/borer/LICENSE')))
assert.equal(JSON.parse(readFileSync(join(dir, 'locale/en.json'), 'utf8')).meta.detail, 'docs/DETAIL.md')
assert.equal(JSON.parse(readFileSync(join(dir, 'locale/zh.json'), 'utf8')).meta.detail, 'docs/DETAIL.zh.md')

const mod = await import(pathToFileURL(join(dir, 'index.js')).href)
assert.equal(mod.name, 'borer-bridge')
assert.deepEqual(mod.inject, ['mcpManager', 'tools'])

const testData = mkdtempSync(join(tmpdir(), 'dsh-borer-unit-'))
try {
  let registration
  let statusTool
  let serverStatus = { state: 'connected', toolCount: 42, connectedAt: Date.now() }
  const ctx = {
    mcpManager: {
      register(name, entry) {
        registration = { name, entry }
        return () => {}
      },
      list() {
        return [{
          name: 'borer',
          configured: true,
          status: serverStatus,
        }]
      },
    },
    tools: {
      register(definition) {
        statusTool = definition
        return () => {}
      },
    },
  }

  mod.apply(ctx, { dataDir: testData })
  assert.equal(registration.name, 'borer')
  assert.equal(registration.entry.transport, 'stdio')
  assert.equal(registration.entry.command, join(dir, 'bin/borer.exe'))
  assert.equal(registration.entry.toolLoading, 'on-demand')
  assert.equal(registration.entry.toolCallTimeoutMs, 120_000)
  assert.equal(registration.entry.startupTimeoutMs, 30_000)
  assert.equal(registration.entry.env.TEMP, join(testData, 'tmp'))
  assert.equal(registration.entry.env.TMP, join(testData, 'tmp'))
  assert.equal(registration.entry.env.BORER_CACHE_DIR, join(testData, 'cache'))
  assert.equal(registration.entry.env.BORER_OUTPUT_DIR, join(testData, 'output'))
  assert.equal(registration.entry.env.BORER_SYMCACHE, join(testData, 'symsrv'))
  for (const sub of ['tmp', 'cache', 'output', 'symsrv']) {
    assert.ok(existsSync(join(testData, sub)), `missing ${sub}`)
  }

  assert.equal(statusTool.name, 'borer_status')
  assert.deepEqual(statusTool.parameters, { type: 'object', properties: {} })
  const text = await statusTool.execute({}, {})
  assert.match(text, /Version: borer 0\.3\.4/)
  assert.match(text, /MCP server "borer": connected \(42 MCP tools offered\)/)
  assert.match(text, /mcp__borer__load_tools/)
  assert.match(text, /read_mcp_resource/)
  assert.match(text, /every chat and agent in this DSH process shares this one borer session/)
  assert.ok(text.includes(
    `Project paths: save_project is relative to ${join(testData, 'output')}; ` +
    `load_project is relative to ${testData} (use output/<name>.json) or may be absolute.`,
  ))
  const blocks = statusTool.output.render({}, text)
  assert.deepEqual(blocks, [{ type: 'text', text }])

  serverStatus = { state: 'failed', reason: 'gave-up', lastError: 'connection refused' }
  const failedText = await statusTool.execute({}, {})
  assert.match(failedText, /MCP server "borer": failed/)
  assert.match(failedText, /last error: connection refused/)
  assert.match(failedText, /disable and re-enable the Borer plugin/)
  assert.doesNotMatch(failedText, /Next: call mcp__borer__load_tools/)

  serverStatus = { state: 'connecting', attempt: 0 }
  assert.match(await statusTool.execute({}, {}), /wait a few seconds and call borer_status again/)

  assert.throws(() => mod.apply(ctx, { dataDir: testData, toolLoading: 'sometimes' }), /toolLoading/)
  assert.throws(
    () => mod.apply(ctx, { dataDir: testData, borerPath: 'no-such-borer.exe' }),
    /borer executable not found/,
  )
  console.log('dsh-borer unit checks passed')
} finally {
  rmSync(testData, { recursive: true, force: true })
}
