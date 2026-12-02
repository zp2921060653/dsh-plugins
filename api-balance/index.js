/**
 * dsh-api-balance - Host half.
 *
 * Reports the balance of every registered LLM provider route, so the Client can
 * show the one behind the Session's current model:
 *  - `deepseek-account`: the signed-in platform account wallet, through the
 *    `deepseekAccount` service.
 *  - pi-ai routes whose base URL is the DeepSeek platform: GET /user/balance
 *    with the API key resolved through the `credentials` service.
 *  - any other route: an explicit `unsupported` answer instead of a guess.
 *
 * The page only ever receives amounts; keys and grants stay on the Host.
 */

export const name = 'api-balance'

/** Route prefix served by this plugin. The Client half appends /snapshot. */
export const API_PREFIX = '/dsh-api-balance/api'

const VERSION = '0.3.0'
const ACCOUNT_PROVIDER = 'deepseek-account'
const DEEPSEEK_BALANCE_PATH = '/user/balance'
const DEFAULT_DEEPSEEK_BASE = 'https://api.deepseek.com'
const REQUEST_TIMEOUT_MS = 12000

/** Auth-shaped failures mean the stored grant is gone, not a transient error. */
const AUTH_FAILURE = /(^|\W)account:\s*(expired|unauthori[sz]ed|invalid[_ ]grant|revoked)(\W|$)|\b401\b|\b403\b/i

function errorMessage(error) {
  if (error === null || error === undefined) return 'unknown error'
  if (typeof error === 'string') return error
  if (typeof error.message === 'string' && error.message !== '') return error.message
  return String(error)
}

function clampInt(value, min, max, fallback) {
  const number = Number(value)
  if (!Number.isFinite(number)) return fallback
  return Math.min(max, Math.max(min, Math.round(number)))
}

function stringOrNull(value) {
  return typeof value === 'string' && value !== '' ? value : null
}

/** Project the wallet shape onto the two fields the page renders. */
function walletsOf(list) {
  if (!Array.isArray(list)) return []
  const wallets = []
  for (const item of list) {
    if (item === null || typeof item !== 'object') continue
    const currency = stringOrNull(item.currency)
    if (currency === null) continue
    wallets.push({ currency, balance: String(item.balance ?? '') })
  }
  return wallets
}

function hostOf(url) {
  try {
    return new URL(String(url)).host
  } catch {
    return null
  }
}

/** Strip a trailing /v1 or slash so `${base}/user/balance` addresses the platform. */
function normalizeBase(url) {
  const base = String(url === undefined || url === null || url === '' ? DEFAULT_DEEPSEEK_BASE : url).trim()
  return base.replace(/\/+$/, '').replace(/\/v1$/, '')
}

function sendJson(res, statusCode, payload) {
  let body
  let status = statusCode
  try {
    body = JSON.stringify(payload)
  } catch (error) {
    status = 500
    body = JSON.stringify({ ok: false, error: 'response serialization failed: ' + errorMessage(error) })
  }
  try {
    res.statusCode = status
    res.setHeader('content-type', 'application/json; charset=utf-8')
    res.setHeader('cache-control', 'no-store')
    res.setHeader('content-length', Buffer.byteLength(body))
    res.end(body)
  } catch {
    /* The page went away during the response; nothing left to report to. */
  }
}

export function apply(ctx, config) {
  const cfg = {
    refreshMs: clampInt(config === undefined ? undefined : config.refreshMs, 15000, 600000, 60000),
    lowThreshold: clampInt(config === undefined ? undefined : config.lowThreshold, 0, 1e12, 10),
    showBonus: !(config !== undefined && config.showBonus === false),
  }

  /** Last batch plus the time it was written; one cache for every provider. */
  let cache = { at: 0, value: null }
  /** One in-flight read shared by concurrent callers. */
  let inflight = null

  const serviceOf = (key) => {
    try {
      return ctx.get(key)
    } catch {
      return undefined
    }
  }

  const accountMeta = {
    version: VERSION,
    locale: 'en',
    timezoneOffsetSeconds: -new Date().getTimezoneOffset() * 60,
  }

  /** Read provider profiles out of the settings namespaces that own them. */
  function settingsValues() {
    const settings = serviceOf('settings')
    if (settings === undefined || settings === null || typeof settings.describe !== 'function') return new Map()
    let descriptors = []
    try {
      descriptors = settings.describe({ redactSecrets: true })
    } catch {
      return new Map()
    }
    const map = new Map()
    for (const descriptor of Array.isArray(descriptors) ? descriptors : []) {
      if (descriptor === null || typeof descriptor !== 'object') continue
      if (typeof descriptor.ns === 'string') map.set(descriptor.ns, descriptor.value)
    }
    return map
  }

  function profileAt(values, namespace, path) {
    let value = values.get(namespace)
    for (const key of Array.isArray(path) ? path : []) {
      if (value === null || typeof value !== 'object') return undefined
      value = Reflect.get(value, key)
    }
    return value !== null && typeof value === 'object' ? value : undefined
  }

  /** Describe every registered route as account / API key / unsupported. */
  function describeProviders() {
    const llm = serviceOf('llm')
    if (llm === undefined || llm === null || typeof llm.listProviders !== 'function') return []
    let routes = []
    try {
      routes = llm.listProviders()
    } catch {
      return []
    }
    let configurable = []
    try {
      configurable = typeof llm.listConfigurableProviders === 'function' ? llm.listConfigurableProviders() : []
    } catch {
      configurable = []
    }
    const entries = (Array.isArray(configurable) ? configurable : [])
      .filter((entry) => entry !== null && typeof entry === 'object' && entry.provider !== ACCOUNT_PROVIDER)
    const values = settingsValues()
    const described = (Array.isArray(routes) ? routes : []).map((route) => describeRoute(route, entries, values))
    // Disambiguate duplicate names so two DeepSeek routes stay distinguishable.
    const counts = new Map()
    for (const item of described) counts.set(item.name, (counts.get(item.name) ?? 0) + 1)
    return described.map((item) => ({ ...item, duplicate: (counts.get(item.name) ?? 0) > 1 }))
  }

  function describeRoute(route, entries, values) {
    const id = String(route === null || route === undefined ? '' : route.id ?? '')
    const name = stringOrNull(route === null || route === undefined ? undefined : route.name) ?? id
    if (id === ACCOUNT_PROVIDER) return { id, name, kind: 'account' }
    const entry = entries.find((candidate) => candidate.provider === id)
    if (entry === undefined) return { id, name, kind: 'unsupported', detail: 'route' }
    const profile = profileAt(values, entry.settingsNs, entry.settingsPath) ?? {}
    const configuredBase = stringOrNull(profile.baseURL) ?? stringOrNull(profile.baseUrl)
    const baseURL = configuredBase ?? stringOrNull(entry.defaultBaseURL) ?? DEFAULT_DEEPSEEK_BASE
    const nativeEnv = Array.isArray(entry.nativeAuth) || entry.nativeAuth === null || entry.nativeAuth === undefined
      ? []
      : (Array.isArray(entry.nativeAuth.env) ? entry.nativeAuth.env : [])
    const authEnv = stringOrNull(profile.apiKeyEnv) ?? (typeof nativeEnv[0] === 'string' ? nativeEnv[0] : undefined)
    const host = hostOf(baseURL)
    const displayName = stringOrNull(profile.displayName)
    const label = displayName ?? name
    if (host === 'api.deepseek.com' || host === 'api.deepseek.com.cn') {
      return { id, name: label, kind: 'deepseek-key', baseURL, authEnv }
    }
    return { id, name: label, kind: 'unsupported', detail: host === null ? 'route' : 'generic' }
  }

  // -- balance readers -----------------------------------------------------

  async function accountBalance() {
    const account = serviceOf('deepseekAccount')
    if (account === undefined || account === null || typeof account.getBalance !== 'function') {
      return { status: 'unsupported', detail: 'account-service' }
    }
    let state = null
    if (typeof account.getState === 'function') {
      try {
        state = await account.getState()
      } catch {
        state = null
      }
    }
    const links = state !== null && typeof state === 'object' && state.links !== null && typeof state.links === 'object'
      ? { topUpUrl: stringOrNull(state.links.topUpUrl) }
      : {}
    if (state !== null && typeof state === 'object' && state.status === 'signed-out') {
      return { status: 'signed-out', ...links }
    }
    let balance
    try {
      balance = await account.getBalance(accountMeta)
    } catch (error) {
      const message = errorMessage(error)
      if (AUTH_FAILURE.test(message)) return { status: 'signed-out', ...links }
      return { status: 'error', error: message, ...links }
    }
    if (balance === null || balance === undefined) return { status: 'signed-out', ...links }
    if (typeof balance !== 'object' || balance.status !== 'ready') {
      return { status: 'failed', reason: 'platform', ...links }
    }
    return {
      status: 'ready',
      wallets: walletsOf(balance.value),
      bonusWallets: walletsOf(balance.bonusWallets),
      topUpUrl: links.topUpUrl ?? 'https://platform.deepseek.com/top_up',
    }
  }

  async function deepseekKeyBalance(provider) {
    if (provider.authEnv === undefined) return { status: 'unconfigured', detail: 'credential' }
    const credentials = serviceOf('credentials')
    if (credentials === undefined || credentials === null || typeof credentials.resolve !== 'function') {
      return { status: 'unconfigured', detail: 'credential-service' }
    }
    let resolved
    try {
      resolved = await credentials.resolve(provider.authEnv)
    } catch (error) {
      return { status: 'error', error: errorMessage(error) }
    }
    const key = resolved === null || resolved === undefined ? undefined : resolved.value
    if (typeof key !== 'string' || key === '') return { status: 'unconfigured', detail: 'credential' }

    const url = normalizeBase(provider.baseURL) + DEEPSEEK_BALANCE_PATH
    let payload
    try {
      const response = await fetch(url, {
        method: 'GET',
        headers: { authorization: 'Bearer ' + key, accept: 'application/json' },
        signal: AbortSignal.timeout(REQUEST_TIMEOUT_MS),
      })
      if (!response.ok) {
        if (response.status === 401 || response.status === 403) {
          return { status: 'unconfigured', detail: 'rejected' }
        }
        return { status: 'failed', reason: 'http', error: 'HTTP ' + response.status }
      }
      payload = await response.json()
    } catch (error) {
      return { status: 'error', error: errorMessage(error) }
    }

    const infos = payload !== null && typeof payload === 'object' && Array.isArray(payload.balance_infos)
      ? payload.balance_infos
      : []
    const wallets = []
    const bonusWallets = []
    for (const info of infos) {
      if (info === null || typeof info !== 'object') continue
      const currency = stringOrNull(info.currency)
      if (currency === null) continue
      const toppedUp = info.topped_up_balance ?? info.total_balance
      const granted = info.granted_balance
      if (toppedUp !== undefined && toppedUp !== null) {
        wallets.push({ currency, balance: String(toppedUp) })
      }
      if (granted !== undefined && granted !== null) {
        bonusWallets.push({ currency, balance: String(granted) })
      }
    }
    return {
      status: 'ready',
      available: payload.is_available !== false,
      wallets,
      bonusWallets,
      topUpUrl: 'https://platform.deepseek.com/top_up',
    }
  }

  async function readProvider(provider) {
    let outcome
    try {
      if (provider.kind === 'account') outcome = await accountBalance()
      else if (provider.kind === 'deepseek-key') outcome = await deepseekKeyBalance(provider)
      else outcome = { status: 'unsupported', detail: provider.detail ?? 'generic' }
    } catch (error) {
      outcome = { status: 'error', error: errorMessage(error) }
    }
    return {
      id: provider.id,
      name: provider.name,
      kind: provider.kind,
      duplicate: provider.duplicate === true,
      detail: outcome.detail ?? provider.detail ?? null,
      status: outcome.status,
      available: outcome.available === undefined ? null : outcome.available === true,
      wallets: Array.isArray(outcome.wallets) ? outcome.wallets : [],
      bonusWallets: cfg.showBonus && Array.isArray(outcome.bonusWallets) ? outcome.bonusWallets : [],
      topUpUrl: stringOrNull(outcome.topUpUrl),
      reason: stringOrNull(outcome.reason),
      error: stringOrNull(outcome.error),
    }
  }

  async function query() {
    const providers = describeProviders()
    const results = await Promise.all(providers.map((provider) => readProvider(provider)))
    return { providers: results }
  }

  async function snapshot(force) {
    const now = Date.now()
    if (!force && cache.value !== null && now - cache.at < cfg.refreshMs) {
      return { ...cache.value, cached: true }
    }
    if (inflight === null) {
      inflight = (async () => {
        let next
        try {
          next = await query()
        } catch (error) {
          next = { providers: [], error: errorMessage(error) }
        }
        const value = {
          ...next,
          updatedAt: new Date().toISOString(),
          refreshMs: cfg.refreshMs,
          lowThreshold: cfg.lowThreshold,
          showBonus: cfg.showBonus,
        }
        cache = { at: Date.now(), value }
        return value
      })().finally(() => {
        inflight = null
      })
    }
    const value = await inflight
    return { ...value, cached: false }
  }

  async function handler(req, res) {
    let url
    try {
      url = new URL(String(req.url || '/'), 'http://127.0.0.1')
    } catch {
      sendJson(res, 400, { ok: false, error: 'malformed request url' })
      return
    }
    if (String(req.method || 'GET').toUpperCase() !== 'GET') {
      try {
        res.setHeader('allow', 'GET')
      } catch {
        /* Header limits are not worth failing the response over. */
      }
      sendJson(res, 405, { ok: false, error: 'method ' + String(req.method) + ' is not supported' })
      return
    }
    const trimmed = url.pathname.replace(/\/+$/, '')
    const relative = trimmed === API_PREFIX
      ? '/'
      : trimmed.startsWith(API_PREFIX + '/')
        ? trimmed.slice(API_PREFIX.length)
        : null
    if (relative !== '/' && relative !== '/snapshot' && relative !== '/refresh') {
      sendJson(res, 404, { ok: false, error: 'unknown endpoint: ' + url.pathname })
      return
    }
    const force = relative === '/refresh' || url.searchParams.get('refresh') === '1'
    try {
      const value = await snapshot(force)
      sendJson(res, 200, { ok: true, ...value })
    } catch (error) {
      sendJson(res, 500, { ok: false, error: errorMessage(error) })
    }
  }

  const install = (scope, webServerOverride) => {
    let webServer = webServerOverride
    if (webServer === undefined || webServer === null) {
      try {
        webServer = scope.webServer
      } catch {
        webServer = undefined
      }
    }
    if (webServer === undefined || webServer === null || typeof webServer.register !== 'function') {
      console.warn('[api-balance] webServer is unavailable; the balance endpoint is not served')
      return
    }
    try {
      scope.effect(() => webServer.register({ kind: 'prefix', path: API_PREFIX, handler }))
      console.log('[api-balance] serving ' + API_PREFIX + '/*')
    } catch (error) {
      console.error('[api-balance] could not register the route: ' + errorMessage(error))
    }
  }

  let existing
  try {
    existing = ctx.get('webServer')
  } catch {
    existing = undefined
  }
  if (existing !== undefined && existing !== null) install(ctx, existing)
  else ctx.inject(['webServer'], (scope) => install(scope))
}