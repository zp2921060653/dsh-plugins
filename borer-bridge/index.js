// dsh-borer — connect borer's own MCP server to DSH through the MCP manager.
//
// Deliberately free of bare package imports: a linked workspace bundle cannot
// rely on the Host's internal `@deepseek-ai/*` packages being resolvable from
// its real directory. Node built-ins are the only imports.

import { execFile } from 'node:child_process'
import { existsSync, mkdirSync } from 'node:fs'
import { dirname, isAbsolute, join, resolve } from 'node:path'
import { fileURLToPath } from 'node:url'
import { promisify } from 'node:util'

const execFileAsync = promisify(execFile)
const HERE = dirname(fileURLToPath(import.meta.url))
const SERVER_NAME = 'borer'
const BUNDLED_VERSION = '0.3.4'

export const name = 'borer-bridge'
export const inject = ['mcpManager', 'tools']

function resolveFromPlugin(value) {
  return isAbsolute(value) ? resolve(value) : resolve(HERE, value)
}

function positiveNumber(value, fallback) {
  return typeof value === 'number' && Number.isFinite(value) && value > 0
    ? Math.floor(value)
    : fallback
}

/**
 * Register borer as a manager-owned stdio MCP server and add a small status
 * tool. The server name is the stable DSH tool namespace `borer`.
 *
 * @param {object} ctx - Host plugin context (`mcpManager` and `tools` injected).
 * @param {object} [rawConfig] - row config; see README and cordis.patch.yml.
 */
export function apply(ctx, rawConfig = {}) {
  const config = rawConfig ?? {}

  const borerPath = typeof config.borerPath === 'string' && config.borerPath.trim() !== ''
    ? resolveFromPlugin(config.borerPath.trim())
    : join(HERE, 'bin', 'borer.exe')
  if (!existsSync(borerPath)) {
    throw new Error(
      `dsh-borer: borer executable not found at ${borerPath}. ` +
      'Set config.borerPath to a borer executable, or reinstall the bundle with its bin/borer.exe.',
    )
  }

  const dataDir = typeof config.dataDir === 'string' && config.dataDir.trim() !== ''
    ? resolveFromPlugin(config.dataDir.trim())
    : join(HERE, 'data')

  const dirs = {
    root: dataDir,
    temp: join(dataDir, 'tmp'),
    cache: join(dataDir, 'cache'),
    output: join(dataDir, 'output'),
    symbols: join(dataDir, 'symsrv'),
  }
  for (const dir of Object.values(dirs)) mkdirSync(dir, { recursive: true })

  const toolLoading = config.toolLoading ?? 'on-demand'
  if (toolLoading !== 'on-demand' && toolLoading !== 'eager') {
    throw new Error(
      `dsh-borer: config.toolLoading must be "on-demand" or "eager", got ${JSON.stringify(toolLoading)}`,
    )
  }

  const toolCallTimeoutMs = positiveNumber(config.toolCallTimeoutMs, 120_000)
  const startupTimeoutMs = positiveNumber(config.startupTimeoutMs, 30_000)

  // borer's relay and cache normally live under the user's temp/AppData
  // directories. On this Windows setup borer.exe is denied creating them, so
  // every writable location borer uses is steered into the workspace data dir.
  // Keeping TEMP/TMP local also lets borer's normal relay (and its `reload`
  // hand-over) work instead of bypassing it with BORER_WORKER.
  const env = {
    TEMP: dirs.temp,
    TMP: dirs.temp,
    BORER_CACHE_DIR: dirs.cache,
    BORER_OUTPUT_DIR: dirs.output,
    BORER_SYMCACHE: dirs.symbols,
    BORER_NO_UPDATE_CHECK: '1',
  }

  ctx.mcpManager.register(SERVER_NAME, {
    transport: 'stdio',
    command: borerPath,
    args: [],
    env,
    cwd: dirs.root,
    toolLoading,
    toolCallTimeoutMs,
    startupTimeoutMs,
  })

  async function readVersion() {
    try {
      const { stdout } = await execFileAsync(borerPath, ['--version'], {
        timeout: 5_000,
        windowsHide: true,
      })
      return stdout.trim() || `borer ${BUNDLED_VERSION}`
    } catch (error) {
      return `unknown (${error instanceof Error ? error.message : String(error)})`
    }
  }

  ctx.tools.register({
    name: 'borer_status',
    description:
      'Show the Borer plugin connection: MCP server state, executable and version, data directory, and how to load Borer tools. ' +
      'Call this before using mcp__borer__* tools if Borer does not appear to be connected.',
    parameters: {
      type: 'object',
      properties: {},
    },
    output: {
      schema: { type: 'string' },
      render: (_args, value) => [{ type: 'text', text: String(value) }],
    },
    execute: async () => {
      const version = await readVersion()
      let view = null
      try {
        view = ctx.mcpManager.list().find(server => server.name === SERVER_NAME) ?? null
      } catch (error) {
        return [
          'Borer plugin: registered',
          `Executable: ${borerPath}`,
          `Version: ${version}`,
          `Data directory: ${dataDir}`,
          `MCP server view unavailable: ${error instanceof Error ? error.message : String(error)}`,
          'Retry: disable and re-enable the Borer plugin in Plugins, then call borer_status again.',
        ].join('\n')
      }

      const status = view?.status
      const state = status?.state ?? 'not registered yet'
      const detail = []
      if (status && 'toolCount' in status) detail.push(`${status.toolCount} MCP tools offered`)
      if (status && 'lastError' in status && status.lastError) detail.push(`last error: ${status.lastError}`)
      if (status && 'attempt' in status) detail.push(`attempt ${status.attempt}`)

      const lines = [
        'Borer plugin: registered',
        `Executable: ${borerPath}`,
        `Version: ${version}`,
        `MCP server "${SERVER_NAME}": ${state}${detail.length ? ` (${detail.join('; ')})` : ''}`,
        `Tool loading: ${toolLoading}`,
        `Data directory: ${dataDir}`,
        `  cache: ${dirs.cache}`,
        `  output: ${dirs.output}`,
        `  temp: ${dirs.temp}`,
        `Resource server name: ${SERVER_NAME}`,
      ]

      if (state === 'connected') {
        if (toolLoading === 'on-demand') {
          lines.push(
            'Next: call mcp__borer__load_tools with raw names from the on-demand catalog, for example ' +
            '["load_binary", "functions", "function_summary", "decompile", "query"].',
          )
        } else {
          lines.push('Next: call mcp__borer__load_binary with an absolute file path, then mcp__borer__query {uri:"borer://triage"}.')
        }
        lines.push(
          `Read a resource with read_mcp_resource {server:"${SERVER_NAME}", uri:"borer://triage"}; ` +
          `discover them with list_mcp_resources / list_mcp_resource_templates.`,
        )
      } else if (state === 'connecting' || state === 'reconnecting') {
        lines.push('Next: the MCP connection is starting or retrying; wait a few seconds and call borer_status again.')
      } else if (state === 'failed' || state === 'closed' || state === 'waiting-credentials' || state === 'waiting-authorization') {
        lines.push(
          'Next: Borer is not connected. Check that the executable above is a working borer 0.3.4 and that the data directory is writable, ' +
          'then disable and re-enable the Borer plugin in Plugins and call borer_status again.',
        )
      } else {
        lines.push('Next: the MCP registration is still being prepared; call borer_status again shortly.')
      }

      lines.push(
        'Shared state: every chat and agent in this DSH process shares this one borer session and one loaded binary; ' +
        'a load_binary call from any chat replaces the target for everyone. Check the target with mcp__borer__binary_info ' +
        'or borer://info, and save annotations before switching targets.',
        `Project paths: save_project is relative to ${dirs.output}; load_project is relative to ${dirs.root} ` +
        '(use output/<name>.json) or may be absolute.',
      )
      return lines.join('\n')
    },
  })
}
