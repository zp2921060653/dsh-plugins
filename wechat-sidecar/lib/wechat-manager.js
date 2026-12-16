// Owns the Python sidecar worker process used by the DSH tools.
//
// The worker speaks one JSON object per line over stdin/stdout. It opens no
// network listener, so message content never leaves the Host <-> child pipe.

import { execFile, spawn } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import readline from 'node:readline'
import { fileURLToPath } from 'node:url'

const PLUGIN_ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..')
const WORKER_SCRIPT = path.join(PLUGIN_ROOT, 'python', 'worker.py')
const BUNDLED_ROOT = path.join(PLUGIN_ROOT, 'python')

export const DEFAULTS = {
  pythonPath: '',
  sidecarDir: '',
  dbDir: '',
  keysFile: '',
  imageDir: '',
  includeSns: false,
  autoRefreshSeconds: 60,
  maxMessageChars: 6000,
  refreshTimeoutMs: 180000,
}

function asBool(value) {
  return value === true || value === 1 || value === '1' || value === 'true' || value === 'on'
}

export function normalizeConfig(raw) {
  const config = { ...DEFAULTS }
  if (!raw || typeof raw !== 'object') return config

  for (const key of ['pythonPath', 'sidecarDir', 'dbDir', 'keysFile', 'imageDir']) {
    if (raw[key] != null) config[key] = String(raw[key]).trim()
  }
  if (raw.includeSns != null) config.includeSns = asBool(raw.includeSns)
  for (const key of ['autoRefreshSeconds', 'maxMessageChars', 'refreshTimeoutMs']) {
    if (raw[key] == null || raw[key] === '') continue
    const value = Number(raw[key])
    if (Number.isFinite(value)) config[key] = Math.max(0, Math.trunc(value))
  }
  config.maxMessageChars = Math.max(100, config.maxMessageChars)
  config.refreshTimeoutMs = Math.max(5000, config.refreshTimeoutMs)
  return config
}

function execFileText(file, args, timeoutMs) {
  return new Promise((resolve, reject) => {
    execFile(file, args, {
      timeout: timeoutMs,
      windowsHide: true,
      encoding: 'utf8',
      maxBuffer: 256 * 1024,
    }, (error, stdout, stderr) => {
      if (error) {
        error.message = (error.message || String(error)) + (stderr ? `\n${stderr}` : '')
        reject(error)
      } else {
        resolve(stdout)
      }
    })
  })
}

export class WeChatManager {
  constructor(config) {
    this.config = config
    this.child = null
    this.stdoutReader = null
    this.stderrReader = null
    this.ready = false
    this.info = null
    this.stderrTail = ''
    this.pending = new Map()
    this.nextId = 1
    this.startPromise = null
    this.starting = null
    this.disposed = false
    this.exitHook = () => {
      try { if (this.child) this.child.kill() } catch { /* ignore */ }
    }
    process.once('exit', this.exitHook)
  }

  resolveSourceRoot() {
    let root = this.config.sidecarDir
      ? path.resolve(this.config.sidecarDir)
      : BUNDLED_ROOT
    // Tolerate pointing directly at the package directory.
    if (
      fs.existsSync(path.join(root, '__init__.py'))
      && fs.existsSync(path.join(root, 'pipeline.py'))
    ) {
      root = path.dirname(root)
    }
    const marker = path.join(root, 'wechat_sidecar', '__init__.py')
    if (!fs.existsSync(marker)) {
      throw new Error(
        '找不到微信 sidecar 源码：' + marker
        + '。sidecarDir 应指向包含 wechat_sidecar 包的目录（例如原项目的 client 目录）。',
      )
    }
    return root
  }

  async resolvePython() {
    const configured = (
      this.config.pythonPath
      || process.env.WECHAT_SIDECAR_PYTHON
      || process.env.CARLENS_WECHAT_PYTHON
      || ''
    ).trim()
    const probe = ['-c', 'import sys; print(sys.executable)']
    if (configured) {
      try {
        await execFileText(configured, probe, 8000)
        return configured
      } catch (error) {
        throw new Error('配置的 Python 不可用：' + configured + '（' + (error.message || error) + '）')
      }
    }

    const candidates = process.platform === 'win32'
      ? ['python', 'python3', 'py']
      : ['python3', 'python']
    const errors = []
    for (const candidate of candidates) {
      try {
        const stdout = await execFileText(candidate, probe, 8000)
        if (stdout && stdout.trim()) return candidate
      } catch (error) {
        errors.push(candidate + ': ' + String(error.message || error).split(/\r?\n/)[0])
      }
    }
    throw new Error(
      '找不到可用的 Python。请在插件配置中设置 pythonPath，'
      + '或把 Python 3.10+（需安装 cryptography，Python 3.14 以下还需 zstandard）加入 PATH。'
      + '已尝试：' + errors.join('; '),
    )
  }

  async ensure() {
    if (this.disposed) throw new Error('微信插件已停用')
    if (this.ready && this.child) return this.info
    if (!this.startPromise) {
      const run = this._start()
      this.startPromise = run
      run.then(
        () => { if (this.startPromise === run) this.startPromise = null },
        () => { if (this.startPromise === run) this.startPromise = null },
      )
    }
    return this.startPromise
  }

  async _start() {
    if (!fs.existsSync(WORKER_SCRIPT)) {
      throw new Error('找不到微信 worker 脚本：' + WORKER_SCRIPT)
    }
    const root = this.resolveSourceRoot()
    const python = await this.resolvePython()

    const env = {
      ...process.env,
      PYTHONIOENCODING: 'utf-8',
      PYTHONUNBUFFERED: '1',
      WECHAT_SIDECAR_ROOT: root,
      WECHAT_INCLUDE_SNS: this.config.includeSns ? '1' : '0',
      WECHAT_AUTO_REFRESH_SECONDS: String(this.config.autoRefreshSeconds),
      WECHAT_MAX_MESSAGE_CHARS: String(this.config.maxMessageChars),
    }
    if (this.config.dbDir) env.WECHAT_DB_DIR = this.config.dbDir
    if (this.config.keysFile) env.WECHAT_KEYS_FILE = this.config.keysFile
    const defaultImageRoot = process.env.DSH_PROFILE_DIR
      || path.join(os.homedir(), '.dsh')
    env.WECHAT_IMAGE_DIR = this.config.imageDir
      ? path.resolve(this.config.imageDir)
      : path.join(defaultImageRoot, 'wechat-images')

    const child = spawn(python, [WORKER_SCRIPT], {
      cwd: root,
      env,
      stdio: ['pipe', 'pipe', 'pipe'],
      windowsHide: true,
    })
    this.child = child
    this.ready = false
    this.info = null
    this.stderrTail = ''

    this.stdoutReader = readline.createInterface({ input: child.stdout })
    this.stdoutReader.on('line', (line) => this._onLine(line))
    this.stderrReader = readline.createInterface({ input: child.stderr })
    this.stderrReader.on('line', (line) => {
      this.stderrTail = (this.stderrTail + '\n' + line).slice(-4000)
    })

    const stop = (reason) => {
      if (this.child !== child) return
      this._onWorkerGone(reason)
    }
    child.once('error', stop)
    child.once('exit', (code, signal) => stop(
      new Error('Python worker 已退出（code=' + code + ', signal=' + signal + '）'),
    ))

    try {
      const hello = await this._rawRequest('hello', {}, 20000)
      const info = hello.info || {}
      if (info.import_error) {
        throw new Error(
          '无法加载微信 sidecar。请确认 Python 已安装 cryptography 或 pycryptodome'
          + '（Python 3.14 以下还需要 zstandard）。\n'
          + 'Python: ' + (info.executable || python) + '\n'
          + '源码目录: ' + root + '\n'
          + '错误: ' + info.import_error,
        )
      }
      this.info = info
      this.ready = true
      return info
    } catch (error) {
      if (this.child === child) {
        try { child.kill() } catch { /* ignore */ }
        this._onWorkerGone(error)
      }
      const detail = this.stderrTail ? '\n' + this.stderrTail.slice(-1200) : ''
      throw new Error((error.message || String(error)) + detail)
    }
  }

  _onLine(line) {
    if (!line) return
    let message
    try {
      message = JSON.parse(line)
    } catch {
      return // ignore stray stdout; sidecar itself only logs to stderr
    }
    if (!message || typeof message !== 'object') return
    const entry = this.pending.get(message.id)
    if (!entry) return
    this.pending.delete(message.id)
    clearTimeout(entry.timer)
    if (message.ok) {
      entry.resolve(message)
    } else {
      const error = new Error(message.error || '微信 worker 返回错误')
      error.code = message.code || 'worker_error'
      entry.reject(error)
    }
  }

  _onWorkerGone(reason) {
    const child = this.child
    this.child = null
    this.ready = false
    this.info = null
    if (this.stdoutReader) {
      try { this.stdoutReader.close() } catch { /* ignore */ }
      this.stdoutReader = null
    }
    if (this.stderrReader) {
      try { this.stderrReader.close() } catch { /* ignore */ }
      this.stderrReader = null
    }
    const detail = this.stderrTail ? '\n' + this.stderrTail.slice(-1200) : ''
    const error = new Error(
      '微信 worker 已停止：' + (reason && reason.message ? reason.message : String(reason)) + detail,
    )
    for (const entry of this.pending.values()) {
      clearTimeout(entry.timer)
      entry.reject(error)
    }
    this.pending.clear()
    if (child) {
      try { child.kill() } catch { /* ignore */ }
    }
  }

  _rawRequest(op, params, timeoutMs) {
    if (!this.child) {
      return Promise.reject(new Error('微信 worker 尚未启动'))
    }
    const id = this.nextId++
    return new Promise((resolve, reject) => {
      const timer = setTimeout(() => {
        this.pending.delete(id)
        const error = new Error(
          '微信 worker 响应超时（' + timeoutMs + 'ms，操作 ' + op + '）',
        )
        error.code = 'timeout'
        reject(error)
      }, timeoutMs)
      if (typeof timer.unref === 'function') timer.unref()
      this.pending.set(id, { resolve, reject, timer, op })
      const line = JSON.stringify({ id, op, params: params || {} }) + '\n'
      this.child.stdin.write(line, (error) => {
        if (!error) return
        clearTimeout(timer)
        this.pending.delete(id)
        reject(error)
      })
    })
  }

  async call(op, params = {}) {
    await this.ensure()
    const response = await this._rawRequest(op, params, this.config.refreshTimeoutMs)
    const { id: _id, ...payload } = response
    return payload
  }

  dispose() {
    if (this.disposed) return
    this.disposed = true
    process.removeListener('exit', this.exitHook)
    const child = this.child
    this._onWorkerGone(new Error('插件已停用'))
    if (child) {
      try { child.kill() } catch { /* ignore */ }
    }
  }
}
