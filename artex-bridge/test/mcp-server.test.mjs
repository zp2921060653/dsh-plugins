import assert from 'node:assert/strict'
import { spawn } from 'node:child_process'
import { createServer } from 'node:http'
import { resolve } from 'node:path'

const dir = resolve(import.meta.dirname, '..')
const exe = resolve(dir, 'bin/artex-mcp-server.exe')
const TOKEN = 'integration-test-token'
const requests = []

function json(res, status, body) {
  res.writeHead(status, { 'content-type': 'application/json' })
  res.end(JSON.stringify(body))
}

const server = createServer((req, res) => {
  const chunks = []
  req.on('data', (chunk) => chunks.push(chunk))
  req.on('end', () => {
    const raw = Buffer.concat(chunks).toString('utf8')
    const body = raw ? JSON.parse(raw) : null
    const url = new URL(req.url, 'http://127.0.0.1')
    requests.push({ method: req.method, url: req.url, path: url.pathname, query: url.search, auth: req.headers.authorization, body })
    if (req.headers.authorization !== `Bearer ${TOKEN}`) {
      json(res, 401, { error: 'unauthorized' })
      return
    }
    const key = `${req.method} ${url.pathname}`
    const routes = new Map([
      ['GET /api/health', { ok: true, version: '0.7.2', route: 'health' }],
      ['GET /api/tasks', { active: '2', tasks: [{ id: '2' }], route: 'tasks' }],
      ['GET /api/tasks/2', { id: '2', route: 'task' }],
      ['GET /api/exploration/findings', { findings: [{ id: '17' }], route: 'findings' }],
      ['GET /api/tasks/2/coverage', { route: 'coverage' }],
      ['GET /api/tasks/2/coverage/frontier', { route: 'frontier' }],
      ['GET /api/tasks/2/egress', { route: 'egress' }],
      ['GET /api/report', { route: 'report' }],
      ['POST /api/tasks', { id: '99', route: 'create' }],
      ['POST /api/exploration/findings/17/retests', { id: 'retest-1', route: 'retest' }],
    ])
    const hit = routes.get(key)
    if (!hit) {
      json(res, 404, { error: 'no mock route', key })
      return
    }
    json(res, 200, hit)
  })
})
await new Promise((resolveListen) => server.listen(0, '127.0.0.1', resolveListen))
const url = `http://127.0.0.1:${server.address().port}`

const child = spawn(exe, [], {
  stdio: ['pipe', 'pipe', 'pipe'],
  env: { ...process.env, ARTEX_URL: url, ARTEX_TOKEN: TOKEN },
})
let buffer = ''
let nextId = 1
const waiting = new Map()
child.stdout.setEncoding('utf8')
child.stdout.on('data', (chunk) => {
  buffer += chunk
  let newline
  while ((newline = buffer.indexOf('\n')) >= 0) {
    const line = buffer.slice(0, newline).trim()
    buffer = buffer.slice(newline + 1)
    if (!line) continue
    const message = JSON.parse(line)
    const resolveReply = waiting.get(message.id)
    if (resolveReply) {
      waiting.delete(message.id)
      resolveReply(message)
    }
  }
})
let stderr = ''
child.stderr.setEncoding('utf8')
child.stderr.on('data', (chunk) => { stderr += chunk })

function request(method, params = {}) {
  const id = nextId++
  return new Promise((resolveReply, reject) => {
    const timer = setTimeout(() => reject(new Error(`timeout waiting for ${method}: ${stderr}`)), 10_000)
    waiting.set(id, (message) => {
      clearTimeout(timer)
      resolveReply(message)
    })
    child.stdin.write(`${JSON.stringify({ jsonrpc: '2.0', id, method, params })}\n`)
  })
}

async function call(name, args = {}) {
  const message = await request('tools/call', { name, arguments: args })
  assert.ok(message.result, `no result for ${name}: ${JSON.stringify(message)}`)
  assert.ok(message.result.content?.[0]?.text, `no text for ${name}`)
  return {
    isError: message.result.isError === true,
    text: message.result.content[0].text,
    json: message.result.isError ? null : JSON.parse(message.result.content[0].text),
  }
}

try {
  const init = await request('initialize', {
    protocolVersion: '2024-11-05',
    capabilities: {},
    clientInfo: { name: 'dsh-artex-test', version: '0.1.0' },
  })
  assert.equal(init.result.serverInfo.name, 'artex-mcp-server')
  assert.equal(init.result.serverInfo.version, '0.1.0')
  assert.equal(init.result.protocolVersion, '2024-11-05')
  child.stdin.write(`${JSON.stringify({ jsonrpc: '2.0', method: 'notifications/initialized' })}\n`)

  const listed = await request('tools/list')
  const names = listed.result.tools.map((tool) => tool.name).sort()
  assert.deepEqual(names, [
    'artex_create_task', 'artex_get_task', 'artex_get_task_coverage',
    'artex_get_task_egress', 'artex_get_task_frontier', 'artex_get_task_report',
    'artex_health', 'artex_list_findings', 'artex_list_tasks', 'artex_start_finding_retest',
  ])

  assert.equal((await call('artex_health')).json.route, 'health')
  assert.equal((await call('artex_list_tasks')).json.route, 'tasks')
  assert.equal((await call('artex_get_task', { task_id: '2' })).json.route, 'task')
  assert.equal((await call('artex_list_findings')).json.route, 'findings')
  assert.equal((await call('artex_list_findings', { task_id: '2' })).json.route, 'findings')
  assert.equal((await call('artex_get_task_coverage', { task_id: '2' })).json.route, 'coverage')
  assert.equal((await call('artex_get_task_frontier', { task_id: '2', limit: 7 })).json.route, 'frontier')
  assert.equal((await call('artex_get_task_egress', { task_id: '2' })).json.route, 'egress')
  assert.equal((await call('artex_get_task_report', { task_id: '2' })).json.route, 'report')
  assert.equal((await call('artex_create_task', {
    name: ' demo ',
    description: ' scoped target ',
    goal: ' verify scope ',
    task_mode: 'coverage',
    coverage_profile: 'web_api',
  })).json.route, 'create')
  assert.equal((await call('artex_start_finding_retest', { finding_id: '17', notes: ' recheck ' })).json.route, 'retest')

  assert.equal(requests.length, 11)
  assert.ok(requests.every((entry) => entry.auth === `Bearer ${TOKEN}`))
  const create = requests.find((entry) => entry.method === 'POST' && entry.path === '/api/tasks')
  assert.deepEqual(create.body, {
    name: 'demo', description: 'scoped target', goal: 'verify scope',
    task_mode: 'coverage', coverage_profile: 'web_api',
  })
  const findingsFilter = requests.find((entry) => entry.path === '/api/exploration/findings' && entry.query === '?task=2')
  assert.ok(findingsFilter, 'task filter was forwarded as query')
  const frontier = requests.find((entry) => entry.path === '/api/tasks/2/coverage/frontier')
  assert.equal(frontier.query, '?limit=7')
  const retest = requests.find((entry) => entry.path.endsWith('/retests'))
  assert.equal(retest.method, 'POST')
  assert.deepEqual(retest.body, { notes: 'recheck' })

  const beforeInvalid = requests.length
  const invalid = await call('artex_get_task', { task_id: 'abc' })
  assert.equal(invalid.isError, true)
  assert.match(invalid.text, /invalid task_id: must be a positive integer/)
  assert.equal(requests.length, beforeInvalid, 'invalid IDs must not reach the HTTP API')

  child.stdin.end()
  await new Promise((resolveExit) => child.once('exit', resolveExit))
  console.log('dsh-artex official MCP server integration checks passed (10 tools)')
} finally {
  if (!child.killed) child.kill()
  await new Promise((resolveClose) => server.close(resolveClose))
}
