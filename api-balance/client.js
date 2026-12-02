/**
 * dsh-api-balance - browser half.
 *
 * Follows the Session's current model: the composer line names the provider
 * behind the selected model and shows that provider's balance, and the settings
 * page lists every provider's balance at once.
 *
 * Data channel: same-origin GET /dsh-api-balance/api/snapshot, served by the
 * Host half. The page receives amounts only.
 */

window.__ModuleLoader__.load({
  id: 'dsh-api-balance',
  factory: (require) => {
    const React = require('react')
    const h = React.createElement

    const API_BASE = '/dsh-api-balance/api'
    const FALLBACK_REFRESH_MS = 60000
    const NS = 'apiBalance'

    const CURRENCY_SYMBOL = { CNY: '¥', USD: '$' }

    const DICT = {
      zh: {
        'title': 'API 余额',
        'nav': 'API 余额',
        'kind.account': '账号',
        'kind.key': 'API Key',
        'label.balance': '充值余额',
        'label.bonus': '赠金',
        'label.lastUpdate': '最近更新',
        'label.refresh': '刷新',
        'label.refreshing': '刷新中',
        'label.topUp': '充值',
        'state.loading': '读取中…',
        'state.signedOut': '未登录',
        'state.unconfigured': '未配置 Key',
        'state.unsupportedApi': '不支持余额查询',
        'state.failed': '读取失败',
        'hint.signedOut': '在「设置 → 账号与余额」登录',
        'hint.unconfigured': '在「设置 → 模型」里填入该供应商的 API Key',
        'hint.rejected': 'API Key 被拒绝，请在「设置 → 模型」里更新',
        'hint.noBalanceApi': '该 API 没有公开的余额接口',
        'hint.noAdapter': '这个路由没有余额适配器',
        'hint.stale': '更新失败，稍后自动重试',
        'hint.platform': '暂时无法从平台读取余额，稍后会自动重试',
        'hint.low': '余额偏低',
        'hint.wallets': '金额为充值余额与赠金之和，两者分开计费。',
        'aria.refresh': '刷新 API 余额',
        'aria.topUp': '在浏览器中打开 DeepSeek 平台充值页',
        'aria.unknown': '当前模型没有可显示的余额',
      },
      en: {
        'title': 'API balance',
        'nav': 'API balance',
        'kind.account': 'account',
        'kind.key': 'API key',
        'label.balance': 'Recharge balance',
        'label.bonus': 'Bonus',
        'label.lastUpdate': 'Last updated',
        'label.refresh': 'Refresh',
        'label.refreshing': 'Refreshing',
        'label.topUp': 'Top up',
        'state.loading': 'Loading…',
        'state.signedOut': 'Signed out',
        'state.unconfigured': 'No API key',
        'state.unsupportedApi': 'No balance API',
        'state.failed': 'Read failed',
        'hint.signedOut': 'Sign in from Settings → Account & balance',
        'hint.unconfigured': 'Add this provider API key in Settings → Models',
        'hint.rejected': 'The API key was rejected; update it in Settings → Models',
        'hint.noBalanceApi': 'This API exposes no public balance endpoint',
        'hint.noAdapter': 'This route has no balance adapter',
        'hint.stale': 'Update failed; retrying automatically',
        'hint.platform': 'The balance is temporarily unavailable; it will retry automatically',
        'hint.low': 'The balance is low',
        'hint.wallets': 'Amounts are recharge plus bonus balance; the two are billed separately.',
        'aria.refresh': 'Refresh the API balance',
        'aria.topUp': 'Open the DeepSeek platform top-up page in the browser',
        'aria.unknown': 'No balance is available for the current model',
      },
    }

    const CONTENT_SIZE = 'calc(var(--dsh-content-font-size-secondary, 13px) - 1px)'
    const CONTENT_LINE = 'calc(20px + var(--dsh-content-font-delta-secondary, 0px))'

    const CSS = [
      '.ab-line{display:flex;align-items:center;gap:6px;min-width:0;padding:1px 2px;font-family:inherit;font-size:' + CONTENT_SIZE + ';line-height:' + CONTENT_LINE + ';color:var(--dsw-alias-label-tertiary)}',
      '.ab-icon{display:flex;align-items:center;flex:none;color:var(--dsw-alias-label-tertiary)}',
      '.ab-label{flex:none;color:var(--dsw-alias-label-secondary)}',
      '.ab-amount{flex:none;font-weight:500;font-variant-numeric:tabular-nums;color:var(--dsw-alias-label-secondary);letter-spacing:0.2px}',
      '.ab-amount.ab-warn{color:var(--dsw-alias-state-warn-primary)}',
      '.ab-amount.ab-error{color:var(--dsw-alias-state-error-primary)}',
      '.ab-meta{min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap;color:var(--dsw-alias-label-tertiary);font-variant-numeric:tabular-nums}',
      '.ab-meta.ab-bonus{color:var(--dsw-alias-label-secondary)}',
      '.ab-meta.ab-stale{color:var(--dsw-alias-state-warn-primary)}',
      '.ab-sep{flex:none;color:var(--dsw-alias-label-tertiary)}',
      '.ab-action{flex:none;display:inline-flex;align-items:center;min-height:20px;padding:0 6px;border:none;border-radius:var(--dsw-radius-sm, 6px);background:transparent;color:var(--dsw-alias-label-secondary);font:inherit;line-height:inherit;cursor:pointer;text-decoration:none}',
      '@media (hover:hover){.ab-action:hover{background:var(--dsw-alias-interactive-bg-hover);color:var(--dsw-alias-label-primary)}}',
      '.ab-action[disabled]{opacity:0.55;cursor:default}',
      '.ab-action.ab-topup{color:var(--dsw-alias-link, var(--dsw-alias-label-secondary))}',
      '.ab-page{display:flex;flex-direction:column;gap:2px;max-width:620px;padding:2px 0 8px;font-family:inherit;font-size:13px;line-height:20px;color:var(--dsw-alias-label-secondary)}',
      '.ab-rows{display:flex;flex-direction:column} .ab-rows .ab-row:last-child{border-bottom:none}',
      '.ab-row{display:flex;align-items:baseline;justify-content:space-between;gap:16px;padding:6px 0;border-bottom:1px solid var(--dsw-alias-border-l1)}',
      '.ab-row-label{color:var(--dsw-alias-label-secondary)}',
      '.ab-row-kind{margin-left:6px;color:var(--dsw-alias-label-tertiary);font-size:11px}',
      '.ab-row-value{font-variant-numeric:tabular-nums;color:var(--dsw-alias-label-primary);font-weight:500;text-align:right}',
      '.ab-row-value.ab-warn{color:var(--dsw-alias-state-warn-primary)}',
      '.ab-row-value.ab-muted{color:var(--dsw-alias-label-tertiary);font-weight:400}',
      '.ab-row-value.ab-error{color:var(--dsw-alias-state-error-primary);font-weight:400}',
      '.ab-note{margin:8px 0 0;font-size:12px;line-height:18px;color:var(--dsw-alias-label-tertiary)}',
      '.ab-note.ab-note-warn{color:var(--dsw-alias-state-warn-primary)}',
      '.ab-note.ab-note-error{color:var(--dsw-alias-state-error-primary)}',
      '.ab-actions{display:flex;align-items:center;gap:8px;margin-top:12px}',
      '.ab-button{display:inline-flex;align-items:center;justify-content:center;height:28px;padding:0 12px;border-radius:var(--dsw-radius-sm, 8px);border:1px solid var(--dsw-alias-border-l1);background:var(--dsw-alias-bg-layer-2);color:var(--dsw-alias-label-primary);font:inherit;font-size:12px;cursor:pointer;text-decoration:none}',
      '.ab-button:hover{background:var(--dsw-alias-interactive-bg-hover)}',
      '.ab-button[disabled]{opacity:0.55;cursor:default}',
      '.ab-button.ab-link{border-color:transparent;background:transparent;color:var(--dsw-alias-link, var(--dsw-alias-label-secondary))}',
      '.ab-button.ab-link:hover{background:var(--dsw-alias-interactive-bg-hover)}',
    ].join('\n')
    // -- formatting ---------------------------------------------------------

    function numberOrNull(value) {
      if (value === null || value === undefined) return null
      const text = String(value).trim()
      if (text === '') return null
      const number = Number(text)
      return Number.isFinite(number) ? number : null
    }

    function addCommas(text) {
      const parts = text.split('.')
      const integer = Number(parts[0])
      const head = Number.isFinite(integer) ? integer.toLocaleString('en-US') : parts[0]
      return parts.length > 1 ? head + '.' + parts[1] : head
    }

    /** Truncate a decimal string to two fraction digits without float rounding. */
    function truncateDecimal(value) {
      const match = /^(-?)(\d+)(?:\.(\d*))?$/.exec(String(value).trim())
      if (match === null) return null
      const sign = match[1]
      const integer = match[2]
      const fraction = (match[3] === undefined ? '' : match[3]).padEnd(2, '0').slice(0, 2)
      return sign + integer + '.' + fraction
    }

    function symbolOf(currency) {
      return CURRENCY_SYMBOL[currency] ?? (currency === '' ? '' : currency + ' ')
    }

    /** Same display rules as the shipped account page: truncated cents, `<0.01`, grouping. */
    function formatAmount(wallet) {
      if (wallet === null || wallet === undefined) return null
      const symbol = symbolOf(wallet.currency)
      const value = numberOrNull(wallet.balance)
      const fixed = truncateDecimal(wallet.balance)
      if (value === null || fixed === null) return String(wallet.balance)
      if (value === 0) return symbol + '0.00'
      if (value < 0) {
        if (Math.abs(value) < 0.01) return '-' + symbol + '0.01'
        return '-' + symbol + addCommas(fixed.slice(1))
      }
      if (value < 0.01) return '<' + symbol + '0.01'
      return symbol + addCommas(fixed)
    }

    function centsOf(value) {
      const fixed = truncateDecimal(value)
      if (fixed === null) return null
      const negative = fixed.startsWith('-')
      const whole = fixed.replace('-', '').split('.')
      try {
        const cents = BigInt(whole[0]) * 100n + BigInt(whole[1])
        return negative ? -cents : cents
      } catch {
        return null
      }
    }

    function formatCents(cents, currency) {
      if (cents === null) return null
      const symbol = symbolOf(currency)
      const negative = cents < 0n
      const abs = negative ? -cents : cents
      const whole = (abs / 100n).toString()
      const fraction = (abs % 100n).toString().padStart(2, '0')
      return (negative ? '-' : '') + symbol + addCommas(whole + '.' + fraction)
    }

    function sumCents(wallets, currency) {
      let total = null
      for (const wallet of wallets) {
        if (wallet === null || wallet === undefined || wallet.currency !== currency) continue
        const cents = centsOf(wallet.balance)
        if (cents === null) continue
        total = (total === null ? 0n : total) + cents
      }
      return total
    }

    function pickPrimary(wallets) {
      if (!Array.isArray(wallets) || wallets.length === 0) return null
      return wallets.find((wallet) => wallet.currency === 'CNY')
        ?? wallets.find((wallet) => wallet.currency === 'USD')
        ?? wallets[0]
    }

    function clockText(iso) {
      const date = iso === null || iso === undefined ? null : new Date(iso)
      if (date === null || Number.isNaN(date.getTime())) return '--:--:--'
      const pad = (value) => String(value).padStart(2, '0')
      return pad(date.getHours()) + ':' + pad(date.getMinutes()) + ':' + pad(date.getSeconds())
    }

    function firstLine(message) {
      const text = String(message === null || message === undefined ? '' : message).trim()
      if (text === '') return ''
      return text.length > 120 ? text.slice(0, 117) + '…' : text
    }

    function currentLocaleId(locale) {
      if (locale === undefined || locale === null) return 'en'
      try {
        const snapshot = locale.getSnapshot()
        if (snapshot !== null && typeof snapshot === 'object' && typeof snapshot.active === 'string') {
          return snapshot.active
        }
      } catch {
        /* Fall through to the neutral default. */
      }
      return 'en'
    }

    async function fetchSnapshot(force, localeId) {
      const params = []
      if (force) params.push('refresh=1')
      if (typeof localeId === 'string' && localeId !== '') params.push('locale=' + encodeURIComponent(localeId))
      const suffix = params.length === 0 ? '' : '?' + params.join('&')
      const response = await fetch(API_BASE + '/snapshot' + suffix, {
        credentials: 'same-origin',
        cache: 'no-store',
      })
      let body = null
      try {
        body = await response.json()
      } catch {
        body = null
      }
      if (!response.ok || body === null || body.ok !== true) {
        const reason = body !== null && typeof body.error === 'string' && body.error !== ''
          ? body.error
          : 'HTTP ' + response.status
        throw new Error(reason)
      }
      return body
    }

    // -- data ---------------------------------------------------------------

    /**
     * One poller per mounted surface. `busy` guards re-entry, `refreshing`
     * distinguishes a user click from a background poll so the button label
     * never changes on its own.
     */
    function useBalance(api) {
      const [data, setData] = React.useState(null)
      const [failure, setFailure] = React.useState(null)
      const [refreshing, setRefreshing] = React.useState(false)
      const busy = React.useRef(false)
      const pending = React.useRef(false)

      const load = React.useCallback(async (force, userInitiated) => {
        if (busy.current) {
          // A click during an in-flight poll still has to be honored: replay it
          // after the current request settles instead of dropping it silently.
          if (force === true) pending.current = true
          if (userInitiated === true) setRefreshing(true)
          return
        }
        busy.current = true
        if (userInitiated === true) setRefreshing(true)
        try {
          const next = await api(force === true)
          setData(next)
          setFailure(null)
        } catch (error) {
          setFailure(error !== null && error !== undefined && error.message !== undefined
            ? String(error.message)
            : String(error))
        } finally {
          busy.current = false
          setRefreshing(false)
          if (pending.current) {
            pending.current = false
            load(true, false)
          }
        }
      }, [api])

      const refreshMs = data !== null && numberOrNull(data.refreshMs) !== null && numberOrNull(data.refreshMs) >= 15000
        ? numberOrNull(data.refreshMs)
        : FALLBACK_REFRESH_MS

      React.useEffect(() => { load(false, false) }, [load])

      React.useEffect(() => {
        const timer = setInterval(() => {
          if (!document.hidden) load(false, false)
        }, refreshMs)
        return () => clearInterval(timer)
      }, [load, refreshMs])

      React.useEffect(() => {
        const onVisible = () => {
          if (!document.hidden) load(false, false)
        }
        document.addEventListener('visibilitychange', onVisible)
        return () => document.removeEventListener('visibilitychange', onVisible)
      }, [load])

      return {
        data,
        failure,
        refreshing,
        failed: failure !== null,
        stale: data !== null && failure !== null,
        refresh: () => load(true, true),
      }
    }

    /** Re-render on locale switches so bound text follows the active language. */
    function useLocaleTick(locale) {
      const [, setTick] = React.useState(0)
      React.useEffect(() => {
        if (locale === undefined || locale === null || typeof locale.subscribe !== 'function') return undefined
        return locale.subscribe(() => { setTick((value) => value + 1) })
      }, [locale])
    }

    /** The provider id behind this Session's current model, live. */
    function useCurrentProvider(modelDirectories, sessionId) {
      const read = React.useCallback(() => {
        if (modelDirectories === undefined || modelDirectories === null || sessionId === undefined || sessionId === null) {
          return null
        }
        try {
          const directory = modelDirectories.directoryFor(sessionId)
          const snapshot = directory.store.getSnapshot()
          if (snapshot === null || snapshot === undefined || snapshot.current === null) return null
          return String(snapshot.current.provider)
        } catch {
          return null
        }
      }, [modelDirectories, sessionId])

      const [provider, setProvider] = React.useState(read)

      React.useEffect(() => { setProvider(read()) }, [read])

      React.useEffect(() => {
        if (modelDirectories === undefined || modelDirectories === null || sessionId === undefined || sessionId === null) {
          return undefined
        }
        let store
        try {
          store = modelDirectories.directoryFor(sessionId).store
        } catch {
          return undefined
        }
        if (store === undefined || store === null || typeof store.subscribe !== 'function') return undefined
        const listener = () => { setProvider(read()) }
        const dispose = store.subscribe(listener)
        return () => {
          if (typeof dispose === 'function') dispose()
        }
      }, [modelDirectories, sessionId, read])

      return provider
    }
    // -- view helpers -------------------------------------------------------

    function WalletIcon({ size }) {
      return h('svg', {
        width: size,
        height: size,
        viewBox: '0 0 36 36',
        'aria-hidden': 'true',
        style: { display: 'block' },
      }, h('rect', {
        x: 5.5, y: 9.5, width: 25, height: 17, rx: 4.5,
        fill: 'none', stroke: 'currentColor', strokeWidth: 2.6,
      }), h('circle', { cx: 25.5, cy: 18, r: 2.2, fill: 'currentColor' }))
    }

    function providerList(data) {
      return data !== null && data !== undefined && Array.isArray(data.providers) ? data.providers : []
    }

    /** The provider behind the current model, or the account route as a fallback. */
    function resolveProvider(data, providerId) {
      const providers = providerList(data)
      if (providers.length === 0) return null
      if (typeof providerId === 'string' && providerId !== '') {
        const found = providers.find((item) => item !== null && item.id === providerId)
        if (found !== undefined) return found
        const prefixed = providers.find((item) => item !== null && typeof item.id === 'string'
          && (item.id.startsWith(providerId) || providerId.startsWith(item.id)))
        if (prefixed !== undefined) return prefixed
      }
      return providers.find((item) => item !== null && item.kind === 'account') ?? providers[0]
    }

    function kindLabel(provider, t) {
      if (provider === null || provider === undefined) return ''
      if (provider.kind === 'account') return t('kind.account')
      if (provider.kind === 'deepseek-key') return t('kind.key')
      return ''
    }

    function nameOf(provider, t) {
      if (provider === null || provider === undefined) return t('title')
      const label = kindLabel(provider, t)
      if (provider.duplicate === true && label !== '') return String(provider.name) + ' · ' + label
      return String(provider.name)
    }

    /** Amounts and status text for one provider entry. */
    function modelOf(provider, data, t) {
      const wallets = provider !== null && Array.isArray(provider.wallets) ? provider.wallets : []
      const bonusWallets = provider !== null && Array.isArray(provider.bonusWallets) ? provider.bonusWallets : []
      const primaryWallet = pickPrimary(wallets) ?? pickPrimary(bonusWallets)
      const currency = primaryWallet === null ? null : primaryWallet.currency
      const rechargeCents = currency === null ? null : sumCents(wallets, currency)
      const bonusCents = currency === null ? null : sumCents(bonusWallets, currency)
      const totalCents = currency === null
        ? null
        : (rechargeCents === null ? 0n : rechargeCents) + (bonusCents === null ? 0n : bonusCents)
      const threshold = data !== null && data !== undefined ? numberOrNull(data.lowThreshold) : null
      const thresholdCents = threshold === null ? null : BigInt(Math.round(threshold * 100))
      const low = totalCents !== null && totalCents > 0n && thresholdCents !== null && thresholdCents > 0n
        && totalCents < thresholdCents
      const hasSubCent = totalCents === 0n && [...wallets, ...bonusWallets].some((wallet) => {
        const value = numberOrNull(wallet.balance)
        return value !== null && value > 0
      })
      let headline = null
      if (currency !== null && totalCents !== null) {
        headline = hasSubCent ? '<' + symbolOf(currency) + '0.01' : formatCents(totalCents, currency)
      }
      return {
        name: nameOf(provider, t),
        kind: kindLabel(provider, t),
        status: provider === null ? 'unknown' : String(provider.status),
        detail: provider !== null && typeof provider.detail === 'string' ? provider.detail : null,
        headline,
        currency,
        low,
        bonusText: bonusCents !== null && bonusCents > 0n && currency !== null ? formatCents(bonusCents, currency) : null,
        rechargeText: rechargeCents !== null && currency !== null ? formatCents(rechargeCents, currency) : null,
        topUpUrl: provider !== null && typeof provider.topUpUrl === 'string' && provider.topUpUrl !== ''
          ? provider.topUpUrl
          : null,
        reason: provider !== null && typeof provider.reason === 'string' ? provider.reason : null,
        error: provider !== null && typeof provider.error === 'string' ? provider.error : null,
      }
    }

    /** Status text for a provider that has no amount to show. */
    function stateTextOf(status, model, t) {
      if (status === 'signed-out') return { kind: 'plain', text: t('state.signedOut'), hint: t('hint.signedOut') }
      if (status === 'unconfigured') {
        const rejected = model.detail === 'rejected'
        return { kind: 'plain', text: t('state.unconfigured'), hint: rejected ? t('hint.rejected') : t('hint.unconfigured') }
      }
      if (status === 'unsupported') {
        return {
          kind: 'plain',
          text: t('state.unsupportedApi'),
          hint: model.detail === 'generic' ? t('hint.noBalanceApi') : t('hint.noAdapter'),
        }
      }
      if (status === 'failed') return { kind: 'error', text: t('state.failed'), hint: t('hint.platform') }
      if (status === 'error') return { kind: 'error', text: t('state.failed'), hint: '' }
      if (status === 'unknown') return { kind: 'plain', text: t('aria.unknown'), hint: '' }
      return { kind: 'plain', text: t('state.loading'), hint: '' }
    }

    // -- composer dock line -------------------------------------------------

    function BalanceLine(props) {
      const t = typeof props.t === 'function' ? props.t : (key) => key
      useLocaleTick(props.locale)
      const view = useBalance(props.api)
      const providerId = useCurrentProvider(props.modelDirectories, props.sessionId)
      const provider = resolveProvider(view.data, providerId)
      const model = modelOf(provider, view.data, t)
      const status = view.data === null ? (view.failed ? 'error' : 'loading') : model.status
      const ready = status === 'ready' && model.headline !== null
      const fallback = ready ? null : stateTextOf(status, model, t)

      const parts = [h('span', { key: 'icon', className: 'ab-icon' }, h(WalletIcon, { size: 14 }))]
      parts.push(h('span', { key: 'label', className: 'ab-label' }, model.name))

      if (ready) {
        parts.push(h('span', {
          key: 'amount',
          role: 'status',
          className: 'ab-amount' + (model.low ? ' ab-warn' : ''),
        }, model.headline))
        if (model.bonusText !== null) {
          parts.push(h('span', { key: 'bonus-sep', className: 'ab-sep' }, '·'))
          parts.push(h('span', { key: 'bonus', className: 'ab-meta ab-bonus' },
            t('label.bonus') + ' ' + model.bonusText))
        }
        if (model.low) {
          parts.push(h('span', { key: 'low-sep', className: 'ab-sep' }, '·'))
          parts.push(h('span', { key: 'low', className: 'ab-meta ab-stale' }, t('hint.low')))
        }
        if (view.stale) {
          parts.push(h('span', { key: 'stale-sep', className: 'ab-sep' }, '·'))
          parts.push(h('span', { key: 'stale', className: 'ab-meta ab-stale' }, t('hint.stale')))
        }
      } else if (fallback !== null) {
        parts.push(h('span', {
          key: 'amount',
          role: 'status',
          className: 'ab-amount' + (fallback.kind === 'error' ? ' ab-error' : ''),
        }, fallback.text))
        const detail = fallback.hint !== ''
          ? fallback.hint
          : firstLine(view.failure !== null ? view.failure : model.error)
        if (detail !== '') parts.push(h('span', { key: 'hint', className: 'ab-meta' }, detail))
      }

      parts.push(h('button', {
        key: 'refresh',
        type: 'button',
        className: 'ab-action',
        disabled: view.refreshing,
        'aria-label': t('aria.refresh'),
        title: t('aria.refresh'),
        onClick: () => { view.refresh() },
      }, view.refreshing ? t('label.refreshing') : t('label.refresh')))

      if (model.topUpUrl !== null && ready) {
        parts.push(h('a', {
          key: 'topup',
          className: 'ab-action ab-topup',
          href: model.topUpUrl,
          target: '_blank',
          rel: 'noreferrer noopener',
          'aria-label': t('aria.topUp'),
          title: t('aria.topUp'),
        }, t('label.topUp')))
      }

      const summary = ready
        ? model.name + ': ' + model.headline
          + (model.bonusText === null ? '' : ' / ' + t('label.bonus') + ' ' + model.bonusText)
          + (model.rechargeText === null ? '' : ' / ' + t('label.balance') + ' ' + model.rechargeText)
          + (view.data !== null ? ' · ' + clockText(view.data.updatedAt) : '')
        : model.name + ': ' + (fallback === null ? t('state.loading') : fallback.text)

      return h('div', { className: 'ab-line', 'data-dsh-api-balance': status, title: summary }, parts)
    }
    // -- settings page ------------------------------------------------------

    function BalancePage(props) {
      const t = typeof props.t === 'function' ? props.t : (key) => key
      useLocaleTick(props.locale)
      const view = useBalance(props.api)
      const providers = providerList(view.data)

      const rows = []
      const notes = []
      for (const provider of providers) {
        const model = modelOf(provider, view.data, t)
        const ready = model.status === 'ready' && model.headline !== null
        const state = ready ? null : stateTextOf(model.status, model, t)
        rows.push(h('div', { key: 'p-' + String(provider.id), className: 'ab-row' },
          h('span', { className: 'ab-row-label' },
            model.name,
            model.kind === '' || provider.duplicate !== true ? null : h('span', { className: 'ab-row-kind' }, model.kind)),
          h('span', {
            className: 'ab-row-value'
              + (ready && model.low ? ' ab-warn' : '')
              + (ready ? '' : state !== null && state.kind === 'error' ? ' ab-error' : ' ab-muted'),
          }, ready ? model.headline : state === null ? '' : state.text)))
        if (state !== null && state.hint !== '') {
          notes.push(h('p', {
            key: 'n-' + String(provider.id),
            className: 'ab-note' + (state.kind === 'error' ? ' ab-note-error' : ''),
          }, model.name + '：' + state.hint))
        }
        if (ready && model.low) {
          notes.push(h('p', { key: 'l-' + String(provider.id), className: 'ab-note ab-note-warn' },
            model.name + '：' + t('hint.low')))
        }
      }
      if (rows.length === 0) {
        notes.push(h('p', {
          key: 'empty',
          className: 'ab-note' + (view.failed ? ' ab-note-error' : ''),
        }, view.failed ? firstLine(view.failure) : t('state.loading')))
      }
      if (view.stale) {
        notes.push(h('p', { key: 'stale', className: 'ab-note ab-note-warn' }, t('hint.stale')))
      }
      if (rows.length > 0 && view.data !== null) {
        rows.push(h('div', { key: 'updated', className: 'ab-row' },
          h('span', { className: 'ab-row-label' }, t('label.lastUpdate')),
          h('span', { className: 'ab-row-value ab-muted' }, clockText(view.data.updatedAt))))
        notes.push(h('p', { key: 'wallets', className: 'ab-note' }, t('hint.wallets')))
      }

      const firstTopUp = providers
        .map((provider) => modelOf(provider, view.data, t))
        .find((model) => model.topUpUrl !== null && model.headline !== null)

      return h('div', { className: 'ab-page' },
        h('div', { className: 'ab-rows' }, rows),
        notes,
        h('div', { className: 'ab-actions' },
          h('button', {
            type: 'button',
            className: 'ab-button',
            disabled: view.refreshing,
            onClick: () => { view.refresh() },
          }, view.refreshing ? t('label.refreshing') : t('label.refresh')),
          firstTopUp === undefined ? null : h('a', {
            className: 'ab-button ab-link',
            href: firstTopUp.topUpUrl,
            target: '_blank',
            rel: 'noreferrer noopener',
            'aria-label': t('aria.topUp'),
          }, t('label.topUp'))))
    }

    // -- plugin -------------------------------------------------------------

    function apply(ctx) {
      const slots = ctx.get('slots')
      const locale = ctx.get('locale')
      const modelDirectories = ctx.get('modelDirectories')

      let t = (key) => key
      if (locale !== undefined && locale !== null && typeof locale.register === 'function') {
        const disposers = []
        for (const id of ['zh', 'en']) {
          try {
            const dispose = locale.register(NS, id, DICT[id])
            if (typeof dispose === 'function') disposers.push(dispose)
          } catch (error) {
            console.warn('[api-balance] locale registration failed for ' + id + ': ' + error)
          }
        }
        let bound = null
        if (typeof locale.bind === 'function') {
          try {
            bound = locale.bind(NS)
          } catch (error) {
            console.warn('[api-balance] locale bind failed: ' + error)
          }
        }
        t = (key) => {
          if (bound !== null) {
            try {
              const text = bound(key)
              if (typeof text === 'string' && text !== '' && text !== key) return text
            } catch {
              /* Fall through to the bundled English text. */
            }
          }
          return Object.prototype.hasOwnProperty.call(DICT.en, key) ? DICT.en[key] : key
        }
        ctx.effect(() => () => {
          for (const dispose of disposers) {
            try {
              dispose()
            } catch {
              /* Already disposed with its owner. */
            }
          }
        }, 'dsh-api-balance: locale dictionaries')
      }

      const style = document.createElement('style')
      style.setAttribute('data-dsh-api-balance', '')
      style.textContent = CSS
      document.head.appendChild(style)
      ctx.effect(() => () => { style.remove() }, 'dsh-api-balance: styles')

      if (slots === undefined || slots === null) return

      const read = (force) => fetchSnapshot(force === true, currentLocaleId(locale))
      // The model-selection service may mount after this plugin: hold it behind
      // a getter so the line starts following the model as soon as it exists.
      const services = { modelDirectories }
      if (services.modelDirectories === undefined || services.modelDirectories === null) {
        try {
          ctx.inject(['modelDirectories'], (scope) => { services.modelDirectories = scope.modelDirectories })
        } catch (error) {
          console.warn('[api-balance] model directories unavailable: ' + error)
        }
      }
      const face = { api: read, t, locale, get modelDirectories() { return services.modelDirectories } }

      slots.inject('conversation.composer.dock', () => slots.register(
        {
          name: 'conversation.composer.dock',
          id: 'api-balance',
          order: 10,
          label: () => t('title'),
          inject: () => face,
        },
        BalanceLine,
      ))

      slots.inject('settings.section', () => slots.register(
        {
          name: 'settings.section',
          id: 'api-balance',
          order: -5,
          label: () => t('nav'),
          inject: () => face,
        },
        BalancePage,
      ))
    }

    const module = { exports: {} }
    module.exports.inject = ['slots']
    module.exports.apply = apply
    return module.exports
  },
})