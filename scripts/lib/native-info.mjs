/**
 * Read-only native `info` payload straight from the decrypted `work/` SQLite
 * databases with Node's built-in `node:sqlite`.
 *
 * `native-backend.py info` pays ~0.7-1.0 s of Python start-up + imports per
 * call. The session/contact lists are plain tables in `work/session/session.db`
 * and `work/contact/contact.db`, so Node can answer `--list`, `--list-contacts`
 * and the export start-up query in ~60-90 ms instead. Anything unexpected
 * (missing databases, older Node without `node:sqlite`, schema differences)
 * returns null and the caller falls back to the Python backend.
 */
import { existsSync, readdirSync, readFileSync, statSync } from 'node:fs'
import { createRequire } from 'node:module'
import { homedir } from 'node:os'
import { dirname, join, resolve } from 'node:path'
import { expandHome } from './config.mjs'

export const NATIVE_VERSION = 'native-4.2'
export const NATIVE_BACKEND_FILE = 'native-backend.py'

let sqliteModule
export function loadSqlite() {
  if (sqliteModule !== undefined) return sqliteModule
  sqliteModule = null
  try {
    const require = createRequire(import.meta.url)
    // `node:sqlite` is still flagged experimental on Node 22 and prints an
    // ExperimentalWarning on load; keep stderr clean for `--json` consumers.
    const emitWarning = process.emitWarning
    process.emitWarning = function quietSqliteWarning(warning, ...rest) {
      const message = typeof warning === 'string' ? warning : warning?.message
      if (/SQLite is an experimental feature/i.test(String(message || ''))) return
      return emitWarning.call(this, warning, ...rest)
    }
    try {
      sqliteModule = require('node:sqlite')
    } finally {
      process.emitWarning = emitWarning
    }
  } catch {
    sqliteModule = null
  }
  return sqliteModule
}

function isDir(path) {
  try {
    return statSync(path).isDirectory()
  } catch {
    return false
  }
}

function defaultVenvPython() {
  return process.platform === 'win32'
    ? join(homedir(), '.weflow-cli', 'venv', 'Scripts', 'python.exe')
    : join(homedir(), '.weflow-cli', 'venv', 'bin', 'python')
}

/**
 * Interpreter the native backend should run under: `WEFLOW_NATIVE_PYTHON`
 * (set by the 4.2 wrapper), then the config's `venvPython`, then the default
 * venv. Mirrors the shim's lookup so direct spawns behave identically.
 */
export function resolveNativePython() {
  const explicit = process.env.WEFLOW_NATIVE_PYTHON || ''
  if (explicit) return resolve(expandHome(explicit))
  let venv = ''
  try {
    venv = readNativeConfig().venvPython || ''
  } catch {
    venv = ''
  }
  return resolve(expandHome(venv || defaultVenvPython()))
}

/**
 * The native backend only requires `zstandard` and `cryptography`
 * (`check_payload`). Looking for their package directories in the venv's
 * site-packages mirrors that check (~1 ms) without spawning Python to import
 * them (~250-300 ms per process).
 */
function venvRequiredDependencies(pythonPath) {
  if (!pythonPath || !existsSync(pythonPath)) {
    return { zstandard: false, cryptography: false }
  }
  const root = dirname(dirname(pythonPath))
  const siteDirs = []
  if (process.platform === 'win32') {
    siteDirs.push(join(root, 'Lib', 'site-packages'))
  } else {
    // posix venv: <root>/lib/pythonX.Y/site-packages
    try {
      const lib = join(root, 'lib')
      for (const entry of readdirSync(lib, { withFileTypes: true })) {
        if (entry.isDirectory()) siteDirs.push(join(lib, entry.name, 'site-packages'))
      }
    } catch {
      // ignore
    }
  }
  const present = (name) => siteDirs.some((dir) => existsSync(join(dir, name)))
  return { zstandard: present('zstandard'), cryptography: present('cryptography') }
}

/** Python version recorded in `<venv>/pyvenv.cfg` (matches sys.version.split()[0]). */
function venvPythonVersion(pythonPath) {
  if (!pythonPath || !existsSync(pythonPath)) return ''
  try {
    const cfg = readFileSync(join(dirname(dirname(pythonPath)), 'pyvenv.cfg'), 'utf8')
    const line = cfg.split(/\r?\n/).map((item) => item.trim())
      .find((item) => /^version\s*=/i.test(item))
    return line ? line.slice(line.indexOf('=') + 1).trim() : ''
  } catch {
    return ''
  }
}

/** Same lookup as native-backend.py `context()`: env overrides, then the 4.2 config. */
function readNativeConfig() {
  const explicit = process.env.WEFLOW_NATIVE_CONFIG
  const path = explicit || join(homedir(), '.wechat-export', 'wechat42.json')
  try {
    const data = JSON.parse(readFileSync(path, 'utf8'))
    return {
      workDir: typeof data.workDir === 'string' ? data.workDir : '',
      accountRoot: typeof data.accountRoot === 'string' ? data.accountRoot : '',
      venvPython: typeof data.venvPython === 'string' ? data.venvPython : '',
    }
  } catch {
    return { workDir: '', accountRoot: '', venvPython: '' }
  }
}

function openReadOnly(DatabaseSync, path) {
  return new DatabaseSync(path, { readOnly: true })
}

/** Same rows as native-backend.py `contact_rows` (row order, no sort). */
function readContacts(DatabaseSync, dbPath) {
  if (!existsSync(dbPath)) return []
  const db = openReadOnly(DatabaseSync, dbPath)
  try {
    const rows = db.prepare('select username, remark, nick_name from contact').all()
    return rows.map((row) => {
      const username = row.username || ''
      const remark = row.remark || ''
      const nickname = row.nick_name || ''
      return {
        username,
        displayName: remark || nickname || username,
        remark,
        nickname,
        alias: '',
      }
    })
  } finally {
    db.close()
  }
}

/**
 * Same rows as native-backend.py `session_rows`: newest first, `@openim`
 * skipped, display name from the contact table (`remark || nick || username`),
 * truncated to `limit` (0 = unlimited, matching Python's `if limit and ...`).
 */
function readSessions(DatabaseSync, sessionPath, names, limit) {
  if (!existsSync(sessionPath)) return []
  const db = openReadOnly(DatabaseSync, sessionPath)
  try {
    const out = []
    const rows = db.prepare(
      'select username, last_timestamp, summary from SessionTable order by last_timestamp desc',
    ).all()
    for (const row of rows) {
      const username = row.username || ''
      if (!username || username.endsWith('@openim')) continue
      const name = names.get(username) || username
      out.push({
        username,
        displayName: name,
        remark: '',
        nickname: name,
        lastTimestamp: Number(row.last_timestamp) || 0,
        unreadCount: 0,
        summary: row.summary || '',
      })
      if (limit && out.length >= limit) break
    }
    return out
  } finally {
    db.close()
  }
}

function contactNameMap(contactRows) {
  const names = new Map()
  for (const entry of contactRows) names.set(entry.username, entry.displayName)
  return names
}

/**
 * Build the same `{success, version, check, sessions, contacts?}` payload as
 * `native-backend.py info`. Returns null when the JS path cannot answer.
 */
export function localNativeInfo(options = {}) {
  const envWork = process.env.WEFLOW_NATIVE_WORK || ''
  const envAccount = process.env.WEFLOW_NATIVE_ACCOUNT || ''
  const envPython = process.env.WEFLOW_NATIVE_PYTHON || ''
  const needConfig = !(options.workDir || envWork) || !(options.accountRoot || envAccount)
    || !(options.venvPython || envPython)
  let config = { workDir: '', accountRoot: '', venvPython: '' }
  if (needConfig) {
    try {
      config = readNativeConfig()
    } catch {
      config = { workDir: '', accountRoot: '', venvPython: '' }
    }
  }
  const workRaw = options.workDir || envWork || config.workDir
  if (!workRaw) return null
  const work = resolve(expandHome(workRaw))
  if (!isDir(work)) return null
  const sqlite = loadSqlite()
  if (!sqlite?.DatabaseSync) return null
  const { DatabaseSync } = sqlite

  const accountRaw = options.accountRoot || envAccount || config.accountRoot || ''
  const account = accountRaw ? resolve(expandHome(accountRaw)) : ''
  const pythonPath = options.venvPython || envPython || config.venvPython || defaultVenvPython()
  const pythonAvailable = Boolean(pythonPath && existsSync(pythonPath))
  const messageDir = join(work, 'message')
  const messageReady = isDir(messageDir)

  const sessionsLimit = Number(options.sessionsLimit ?? 1000) || 0
  const contactsLimit = Number(options.contactsLimit ?? 5000) || 0
  const withContacts = Boolean(options.withContacts)

  try {
    const contactRows = (sessionsLimit > 0 || withContacts)
      ? readContacts(DatabaseSync, join(work, 'contact', 'contact.db'))
      : []
    const sessions = sessionsLimit > 0
      ? readSessions(DatabaseSync, join(work, 'session', 'session.db'),
        contactNameMap(contactRows), sessionsLimit)
      : []
    const payload = {
      success: true,
      version: NATIVE_VERSION,
      check: {
        success: true,
        schema: 'weflow-check/v1',
        runtime: {
          node: { available: true, version: '' },
          python: {
            available: pythonAvailable,
            version: pythonAvailable ? venvPythonVersion(pythonPath) : '',
          },
        },
        // Mirror `check_payload`: zstandard/cryptography are required. The
        // Python backend verifies by importing them; the venv's site-packages
        // presence is an equivalent ~1 ms check that keeps `pythonReady()`
        // honest without spawning Python.
        dependencies: {
          required: pythonAvailable ? venvRequiredDependencies(pythonPath) : {},
          optional: {},
        },
        configuration: {
          initialized: messageReady,
          messageDatabase: messageReady,
        },
        wechatClient: {
          running: true,
          version: '4.2 (native)',
          dataDirs: account ? [account] : [],
          compatibility: { verdict: 'native' },
        },
      },
      sessions,
    }
    if (withContacts) {
      payload.contacts = contactsLimit > 0 ? contactRows.slice(0, contactsLimit) : contactRows
    }
    return payload
  } catch {
    return null
  }
}
