import {
  promises as fs,
  mkdirSync,
  readdirSync,
  readFileSync,
  statSync,
  writeFileSync,
} from 'node:fs'
import { join, relative, resolve } from 'node:path'

export const STAMP_SCHEMA = 'wechat-export-source-stamp/v1'
export const STAMP_NAME = '.source-stamp.json'
/**
 * While WeChat is running it checkpoints its WAL into the main `.db` files
 * every minute or two; the file size usually stays the same and only the
 * mtime moves. Rebuilding `work/` on every such touch is wasted work, so a
 * short grace window after a refresh tolerates mtime-only changes. Size
 * changes, new/removed databases and key-cache changes are never tolerated.
 */
export const DEFAULT_REFRESH_TTL_SECONDS = 600

function refreshTtlMs() {
  const raw = process.env.WECHAT_EXPORT_REFRESH_TTL_SECONDS
  if (raw !== undefined && String(raw).trim() !== '') {
    const value = Number(raw)
    if (Number.isFinite(value) && value >= 0) return value * 1000
  }
  return DEFAULT_REFRESH_TTL_SECONDS * 1000
}

function parseFingerprint(text) {
  try {
    const value = JSON.parse(text)
    return value && Array.isArray(value.files) ? value : null
  } catch {
    return null
  }
}

/**
 * True when the only difference between two fingerprints is mtime (same
 * database set, same sizes, same key cache). Also requires the stamp to be
 * recent, so a genuine checkpoint eventually triggers one rebuild per TTL.
 */
function onlyMtimeChangedWithinTtl(stamp, currentText) {
  const ttl = refreshTtlMs()
  if (!(ttl > 0)) return false
  const updated = Date.parse(stamp.updatedAt || '')
  if (!Number.isFinite(updated)) return false
  const age = Date.now() - updated
  if (age < 0 || age >= ttl) return false
  const before = parseFingerprint(stamp.fingerprint)
  const after = parseFingerprint(currentText)
  if (!before || !after) return false
  if (JSON.stringify(before.keys) !== JSON.stringify(after.keys)) return false
  if (before.files.length !== after.files.length) return false
  for (let i = 0; i < before.files.length; i += 1) {
    const a = before.files[i]
    const b = after.files[i]
    if (a.path !== b.path || a.size !== b.size) return false
  }
  return true
}

function relPosix(root, abs) {
  return relative(root, abs).split(/[\\/]/).join('/')
}

function relevantSource(rel) {
  if (rel.includes('.db.factory/')) return false
  return /^(?:message|general|contact|session|media|hardlink|head_image|emoticon)\//.test(rel)
}

/** Millisecond mtimes fit exactly in a double; no rounding needed. */
function sourceMtime(ms) {
  return Math.floor(ms)
}

async function walkFiles(root) {
  const out = []
  async function walk(dir) {
    let entries
    try {
      entries = await fs.readdir(dir, { withFileTypes: true })
    } catch {
      return
    }
    for (const entry of entries) {
      const abs = join(dir, entry.name)
      if (entry.isDirectory()) await walk(abs)
      else if (entry.isFile()) out.push(abs)
    }
  }
  await walk(root)
  return out
}

function walkFilesSync(root) {
  const out = []
  function walk(dir) {
    let entries
    try {
      entries = readdirSync(dir, { withFileTypes: true })
    } catch {
      return
    }
    for (const entry of entries) {
      const abs = join(dir, entry.name)
      if (entry.isDirectory()) walk(abs)
      else if (entry.isFile()) out.push(abs)
    }
  }
  walk(root)
  return out
}

function isSourceDb(dataRoot, abs) {
  return /\.db$/i.test(abs) && relevantSource(relPosix(dataRoot, abs))
}

function buildFingerprint(rows, keys) {
  rows.sort((a, b) => a.path.localeCompare(b.path))
  return JSON.stringify({ schema: STAMP_SCHEMA, files: rows, keys })
}

function keysStatSync(keysFile) {
  if (!keysFile) return { path: '', size: 0, mtimeMs: 0 }
  try {
    const stat = statSync(keysFile)
    return { path: resolve(keysFile), size: stat.size, mtimeMs: sourceMtime(stat.mtimeMs) }
  } catch {
    // A missing cache is normal on the first run.
    return { path: '', size: 0, mtimeMs: 0 }
  }
}

/**
 * Signature of the source databases that decryption actually reads.
 *
 * Only the main `.db` files matter: `decrypt_database` reads the main file
 * page by page and never replays `-wal`/`-shm`. While WeChat is running it
 * touches the 4 MB `-wal` files on every message; an earlier version included
 * `-wal`/`-shm` mtimes here and that made almost every command look "changed"
 * and rebuild `work/`. A WAL checkpoint rewrites the main `.db`, which is the
 * change this fingerprint tracks.
 */
export async function sourceFingerprint(accountRoot, keysFile = '') {
  const dataRoot = join(resolve(accountRoot), 'db_storage')
  const rows = []
  for (const abs of await walkFiles(dataRoot)) {
    if (!isSourceDb(dataRoot, abs)) continue
    let stat
    try {
      stat = await fs.stat(abs)
    } catch {
      continue
    }
    rows.push({
      path: relPosix(dataRoot, abs),
      size: stat.size,
      mtimeMs: sourceMtime(stat.mtimeMs),
    })
  }
  let keys = { path: '', size: 0, mtimeMs: 0 }
  if (keysFile) {
    try {
      const stat = await fs.stat(keysFile)
      keys = { path: resolve(keysFile), size: stat.size, mtimeMs: sourceMtime(stat.mtimeMs) }
    } catch {
      // A missing cache is normal on the first run.
    }
  }
  return buildFingerprint(rows, keys)
}

export function sourceFingerprintSync(accountRoot, keysFile = '') {
  const dataRoot = join(resolve(accountRoot), 'db_storage')
  const rows = []
  for (const abs of walkFilesSync(dataRoot)) {
    if (!isSourceDb(dataRoot, abs)) continue
    let stat
    try {
      stat = statSync(abs)
    } catch {
      continue
    }
    rows.push({
      path: relPosix(dataRoot, abs),
      size: stat.size,
      mtimeMs: sourceMtime(stat.mtimeMs),
    })
  }
  return buildFingerprint(rows, keysStatSync(keysFile))
}

export function stampPath(baseDir) {
  return join(resolve(baseDir), STAMP_NAME)
}

export async function readStamp(baseDir) {
  try {
    const data = JSON.parse(await fs.readFile(stampPath(baseDir), 'utf8'))
    return data && data.schema === STAMP_SCHEMA ? data : null
  } catch {
    return null
  }
}

export function readStampSync(baseDir) {
  try {
    const data = JSON.parse(readFileSync(stampPath(baseDir), 'utf8'))
    return data && data.schema === STAMP_SCHEMA ? data : null
  } catch {
    return null
  }
}

function stampValue(payload) {
  return {
    schema: STAMP_SCHEMA,
    ...payload,
    updatedAt: new Date().toISOString(),
  }
}

export async function writeStamp(baseDir, payload) {
  const value = stampValue(payload)
  await fs.mkdir(resolve(baseDir), { recursive: true })
  await fs.writeFile(stampPath(baseDir), `${JSON.stringify(value, null, 2)}\n`, 'utf8')
  return value
}

export function writeStampSync(baseDir, payload) {
  const value = stampValue(payload)
  mkdirSync(resolve(baseDir), { recursive: true })
  writeFileSync(stampPath(baseDir), `${JSON.stringify(value, null, 2)}\n`, 'utf8')
  return value
}

export async function workIsFresh(config) {
  const stamp = await readStamp(config.baseDir)
  if (!stamp || resolve(stamp.accountRoot || '') !== resolve(config.accountRoot)) return false
  const current = await sourceFingerprint(config.accountRoot, join(config.baseDir, 'keys.json'))
  if (stamp.fingerprint === current) return true
  return onlyMtimeChangedWithinTtl(stamp, current)
}

export function workIsFreshSync(config) {
  const stamp = readStampSync(config.baseDir)
  if (!stamp || resolve(stamp.accountRoot || '') !== resolve(config.accountRoot)) return false
  const current = sourceFingerprintSync(config.accountRoot, join(config.baseDir, 'keys.json'))
  if (stamp.fingerprint === current) return true
  return onlyMtimeChangedWithinTtl(stamp, current)
}
