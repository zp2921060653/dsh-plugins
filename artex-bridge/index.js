// dsh-artex — connect ARTEX's official MCP stdio server to DSH through the
// MCP manager. Deliberately free of bare package imports: linked workspace
// bundles cannot rely on DSH's internal packages being resolvable.

import { existsSync, mkdirSync, readFileSync } from 'node:fs'
import { dirname, isAbsolute, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
const SERVER_NAME = 'artex'
const PLUGIN_NAME = 'dsh-artex'
const PLUGIN_VERSION = '0.1.0'
const DEFAULT_URL = 'http://127.0.0.1:8787'

const TOOL_NAMES = [
  'artex_health',
  'artex_list_tasks',
  'artex_get_task',
  'artex_create_task',
  'artex_list_findings',
  'artex_get_task_coverage',
  'artex_get_task_frontier',
  'artex_get_task_egress',
  'artex_get_task_report',
  'artex_start_finding_retest',
]

export const name = 'artex-bridge'
export const inject = ['mcpManager', 'tools']

function message(error) {
  return error instanceof Error ? error.message : String(error)
}

function text(value) {
  return typeof value === 'string' ? value.trim() : ''
}

function positiveNumber(value, fallback) {
  return typeof value === 'number' && Number.isFinite(value) && value > 0
    ? Math.floor(value)
    : fallback
}

function resolveFromHere(value) {
  return isAbsolute(value) ? resolve(value) : resolve(HERE, value)
}

/** Validate and normalize the ARTEX base URL; credentials belong in a token, not the URL. */
export function normalizeArtexUrl(raw) {
  const value = text(raw)
  if (!value) throw new Error(`${PLUGIN_NAME}: config.artexUrl must not be empty`)
  let url
  try {
    url = new URL(value)
  } catch {
    throw new Error(`${PLUGIN_NAME}: config.artexUrl is not a valid URL: ${value}`)
  }
  if (url.protocol !== 'http:' && url.protocol !== 'https:') {
    throw new Error(`${PLUGIN_NAME}: config.artexUrl must use http:// or https://`)
  }
  if (url.username || url.password) {
    throw new Error(`${PLUGIN_NAME}: config.artexUrl must not embed credentials; use tokenEnv or tokenFile instead`)
  }
  if (url.search || url.hash) {
    throw new Error(`${PLUGIN_NAME}: config.artexUrl must be a base URL without a query string or fragment`)
  }
  const host = url.hostname.toLowerCase().replace(/^\[|\]$/g, '')
  const loopback = host === 'localhost' || host === '::1' || /^127(?:\.\d{1,3}){3}$/.test(host)
  if (url.protocol === 'http:' && !loopback) {
    throw new Error(
      `${PLUGIN_NAME}: config.artexUrl must use https:// for a non-loopback host ` +
      '(plain http would send the operator token in clear text)',
    )
  }
  return `${url.origin}${url.pathname.replace(/\/+$/, '')}`
}

/** Optional machine-local overrides, ignored by git; explicit row config still wins. */
function loadLocalConfig() {
  const path = join(HERE, 'local-config.json')
  if (!existsSync(path)) return {}
  let parsed
  try {
    parsed = JSON.parse(readFileSync(path, 'utf8'))
  } catch (error) {
    throw new Error(`${PLUGIN_NAME}: cannot parse ${path}: ${message(error)}`)
  }
  if (parsed === null || typeof parsed !== 'object' || Array.isArray(parsed)) {
    throw new Error(`${PLUGIN_NAME}: ${path} must contain a JSON object`)
  }
  return parsed
}

/**
 * Resolve the operator token. Precedence: config.token, the named environment
 * variable, then tokenFile. A tokenFile is either a raw token or JSON with a
 * `token` / `access_token` string (ARTEX's local-auth.json fits the latter).
 */
function resolveToken(config) {
  const direct = text(config.token)
  if (direct) return { token: direct, source: 'config.token' }

  const envName = text(config.tokenEnv)
  if (envName && text(process.env[envName])) {
    return { token: text(process.env[envName]), source: `environment variable ${envName}` }
  }

  const fileValue = text(config.tokenFile)
  if (!fileValue) return { token: '', source: 'not configured' }
  const tokenPath = resolveFromHere(fileValue)
  if (!existsSync(tokenPath)) {
    throw new Error(`${PLUGIN_NAME}: config.tokenFile was not found: ${tokenPath}`)
  }
  let raw
  try {
    raw = readFileSync(tokenPath, 'utf8').trim()
  } catch (error) {
    throw new Error(`${PLUGIN_NAME}: cannot read config.tokenFile ${tokenPath}: ${message(error)}`)
  }
  let token = raw
  if (raw.startsWith('{')) {
    let parsed
    try {
      parsed = JSON.parse(raw)
    } catch (error) {
      throw new Error(`${PLUGIN_NAME}: config.tokenFile ${tokenPath} is not valid JSON: ${message(error)}`)
    }
    token = text(parsed?.token) || text(parsed?.access_token) || text(parsed?.accessToken)
  }
  if (!token) {
    throw new Error(
      `${PLUGIN_NAME}: config.tokenFile ${tokenPath} contains no token ` +
      '(expected a raw token or JSON with a "token" or "access_token" string)',
    )
  }
  return { token, source: `file ${tokenPath}` }
}

async function httpGet(baseUrl, path, token) {
  const headers = { Accept: 'application/json' }
  if (token) headers.Authorization = `Bearer ${token}`
  let response
  try {
    response = await fetch(baseUrl + path, {
      method: 'GET',
      headers,
      redirect: 'manual',
      signal: AbortSignal.timeout(6_000),
    })
  } catch (error) {
    return { ok: false, transportError: message(error), path }
  }
  if (response.status >= 300 && response.status < 400) {
    return {
      ok: false,
      status: response.status,
      transportError: `redirect HTTP ${response.status} refused`,
      path,
    }
  }
  let body = ''
  try {
    body = await response.text()
  } catch (error) {
    return { ok: false, status: response.status, transportError: message(error), path }
  }
  if (!response.ok) return { ok: false, status: response.status, path }
  let data = null
  try {
    data = body ? JSON.parse(body) : null
  } catch {
    // A reachable server may answer non-JSON on a proxy error page; keep the status.
  }
  return { ok: true, status: response.status, data, text: body, path }
}

function describeMcpView(view) {
  const status = view?.status
  if (!status) return { state: 'not registered yet', detail: '' }
  const parts = []
  if ('toolCount' in status) parts.push(`${status.toolCount} tools offered`)
  if ('attempt' in status) parts.push(`attempt ${status.attempt}`)
  if ('lastError' in status && status.lastError) parts.push(`last error: ${status.lastError}`)
  return { state: status.state ?? 'unknown', detail: parts.join('; ') }
}

/**
 * Register ARTEX's official MCP server and add a read-only `artex_status`
 * diagnostic. The official server owns all HTTP API access; this plugin never
 * bypasses ARTEX's target-gate or command-intercept approvals.
 */
export function apply(ctx, rawConfig = {}) {
  const localConfig = loadLocalConfig()
  const config = {
    artexUrl: text(process.env.ARTEX_URL) || DEFAULT_URL,
    tokenEnv: 'ARTEX_TOKEN',
    toolLoading: 'eager',
    toolCallTimeoutMs: 60_000,
    startupTimeoutMs: 30_000,
    ...localConfig,
    ...(rawConfig ?? {}),
  }

  const artexUrl = normalizeArtexUrl(config.artexUrl)
  const toolLoading = config.toolLoading ?? 'eager'
  if (toolLoading !== 'eager' && toolLoading !== 'on-demand') {
    throw new Error(`${PLUGIN_NAME}: config.toolLoading must be "eager" or "on-demand"`)
  }
  const toolCallTimeoutMs = positiveNumber(config.toolCallTimeoutMs, 60_000)
  const startupTimeoutMs = positiveNumber(config.startupTimeoutMs, 30_000)
  const serverPath = text(config.mcpServerPath)
    ? resolveFromHere(text(config.mcpServerPath))
    : join(HERE, 'bin', 'artex-mcp-server.exe')
  if (!existsSync(serverPath)) {
    throw new Error(
      `${PLUGIN_NAME}: ARTEX MCP server executable not found at ${serverPath}. ` +
      'Reinstall the bundle with its bin/artex-mcp-server.exe or set config.mcpServerPath.',
    )
  }
  const dataDir = text(config.dataDir) ? resolveFromHere(text(config.dataDir)) : join(HERE, 'data')
  mkdirSync(dataDir, { recursive: true })

  const { token, source: tokenSource } = resolveToken(config)
  const env = { ARTEX_URL: artexUrl }
  if (token) env.ARTEX_TOKEN = token

  ctx.mcpManager.register(SERVER_NAME, {
    transport: 'stdio',
    command: serverPath,
    args: [],
    env,
    cwd: dataDir,
    toolLoading,
    toolCallTimeoutMs,
    startupTimeoutMs,
  })

  ctx.tools.register({
    name: 'artex_status',
    description:
      'Check the ARTEX plugin: MCP server state, ARTEX HTTP reachability, token validity (never the token itself), ' +
      'available data, and the next action when something is not ready. Read-only.',
    parameters: {
      type: 'object',
      properties: {},
    },
    output: {
      schema: { type: 'string' },
      render: (_args, value) => [{ type: 'text', text: String(value) }],
    },
    execute: async () => {
      let view = null
      let managerError = ''
      try {
        view = ctx.mcpManager.list().find(server => server.name === SERVER_NAME) ?? null
      } catch (error) {
        managerError = message(error)
      }
      const mcp = describeMcpView(view)
      const connected = mcp.state === 'connected'
      const lines = [
        `${PLUGIN_NAME} ${PLUGIN_VERSION}`,
        `MCP server "${SERVER_NAME}": ${mcp.state}${mcp.detail ? ` (${mcp.detail})` : ''}`,
        `MCP executable: ${serverPath}`,
        `Tool loading: ${toolLoading} (${TOOL_NAMES.length} official ARTEX tools)`,
        `ARTEX URL: ${artexUrl}`,
        `Auth source: ${tokenSource}`,
      ]
      if (managerError) lines.push(`MCP manager error: ${managerError}`)

      const health = await httpGet(artexUrl, '/api/health', token)
      let healthOk = false
      let authState = 'not checked'
      if (health.transportError) {
        lines.push(`ARTEX API: unreachable — ${health.transportError}`)
      } else if (!health.ok) {
        lines.push(`ARTEX API: health returned HTTP ${health.status}`)
      } else {
        healthOk = true
        const info = health.data && typeof health.data === 'object' ? health.data : {}
        const build = info.build && typeof info.build === 'object' ? info.build : {}
        const version = text(info.version) || text(build.version)
        const commit = text(build.commit).slice(0, 12)
        const suffix = [version && `version ${version}`, commit && `commit ${commit}`].filter(Boolean).join(', ')
        lines.push(`ARTEX API: reachable${suffix ? ` — ${suffix}` : ''}${info.ok === false ? ' (health reported not ok)' : ''}`)
      }

      if (healthOk) {
        if (!token) {
          authState = 'missing'
          lines.push(
            'Auth: not configured — set config.tokenEnv to an environment variable containing a token, ' +
            'set config.tokenFile, or set config.token; then reload the plugin',
          )
        } else {
          const tasks = await httpGet(artexUrl, '/api/tasks', token)
          if (tasks.transportError) {
            authState = 'unavailable'
            lines.push(`Auth: probe failed — ${tasks.transportError}`)
          } else if (tasks.ok) {
            authState = 'accepted'
            const data = tasks.data
            const count = Array.isArray(data?.tasks)
              ? data.tasks.length
              : Array.isArray(data)
                ? data.length
                : 'unknown'
            lines.push(`Auth: accepted via ${tokenSource} (${count} task(s) visible)`)
          } else if (tasks.status === 401 || tasks.status === 403) {
            authState = 'rejected'
            lines.push(`Auth: rejected (HTTP ${tasks.status}) via ${tokenSource} — replace the token and reload the plugin`)
          } else {
            authState = 'error'
            lines.push(`Auth: probe returned HTTP ${tasks.status} via ${tokenSource}`)
          }
        }
      }

      if (connected && healthOk && authState === 'accepted') {
        lines.push(
          toolLoading === 'on-demand'
            ? `Ready. Load tools with mcp__${SERVER_NAME}__load_tools using raw names such as artex_health and artex_list_tasks.`
            : `Ready. Use mcp__${SERVER_NAME}__artex_health, mcp__${SERVER_NAME}__artex_list_tasks, ` +
              `mcp__${SERVER_NAME}__artex_list_findings, mcp__${SERVER_NAME}__artex_get_task_report and the other mcp__${SERVER_NAME}__artex_* tools.`,
        )
      } else if (!connected) {
        if (mcp.state === 'connecting' || mcp.state === 'reconnecting') {
          lines.push('Next: the MCP connection is still starting; wait a few seconds and call artex_status again.')
        } else if (mcp.state === 'failed' || mcp.state === 'closed') {
          lines.push(
            'Next: the MCP server is not connected. Check the executable above and the ARTEX settings, ' +
            'then disable and re-enable the ARTEX plugin in Plugins and call artex_status again.',
          )
        } else if (!view) {
          lines.push('Next: enable the ARTEX plugin in Plugins and call artex_status again.')
        } else {
          lines.push('Next: the MCP registration is still being prepared; call artex_status again shortly.')
        }
      } else if (!healthOk) {
        lines.push(
          'Next: the MCP stdio server is connected, but ARTEX is not reachable. Start the ARTEX server ' +
          '(default http://127.0.0.1:8787), or change config.artexUrl, then call artex_status again.',
        )
      } else if (authState === 'missing' || authState === 'rejected' || authState === 'error' || authState === 'unavailable') {
        lines.push(
          'Next: configure a valid ARTEX operator token, reload the ARTEX plugin, then call artex_status again. ' +
          'Most ARTEX tools need the token; artex_health works without it.',
        )
      }

      lines.push(
        'Safety: MCP tools do not approve target-gate or command-intercept requests; those approvals stay in the ARTEX Web UI. ' +
        'Use ARTEX only against systems you are explicitly authorized to test.',
      )
      return lines.join('\n')
    },
  })
}
