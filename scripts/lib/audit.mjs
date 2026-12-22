/**
 * Export completeness audit in-process with Node's `node:sqlite`.
 *
 * Port of `scripts/wechat-audit.py` (work/ mode): counts rows in the
 * decrypted WeChat message DB for the exported window, compares that count
 * with the raw JSON and with `messages.jsonl` + skipped-by-type, checks for
 * duplicates / messages outside the window / missing media files, and with
 * `--deep` reconciles the exact `(local_id, server_id)` id set.
 *
 * Running it here avoids spawning the Python audit (~0.6-1 s per export).
 * The report schema (`wechat-export-audit/v1`), `<output>/audit.json`, the
 * Chinese summary and the exit code (0 complete / 5 incomplete / 1 invalid
 * output) match the Python implementation. The wrapper falls back to Python
 * when `node:sqlite` is unavailable or this port throws.
 */
import { createHash } from 'node:crypto'
import { readdirSync, readFileSync, statSync, writeFileSync } from 'node:fs'
import { basename, isAbsolute, join, resolve } from 'node:path'
import { loadSqlite } from './native-info.mjs'
import { toEpochSeconds } from './time.mjs'

const TABLE_SHARDS = new Map()

export function clearAuditCache() {
  TABLE_SHARDS.clear()
}

export function sqliteAvailable() {
  const sqlite = loadSqlite()
  return Boolean(sqlite && sqlite.DatabaseSync)
}

function isFile(path) {
  try {
    return statSync(path).isFile()
  } catch {
    return false
  }
}

/** Non-null plain object (arrays/strings/numbers become {}). */
function asDict(value) {
  return value && typeof value === 'object' && !Array.isArray(value) ? value : {}
}

/** Python `int(value)` for JSON-ish values; null when not convertible. */
function toInt(value) {
  if (value === null || value === undefined) return null
  if (typeof value === 'boolean') return value ? 1 : 0
  if (typeof value === 'number') return Number.isFinite(value) ? Math.trunc(value) : null
  if (typeof value === 'string') {
    const text = value.trim()
    if (/^[+-]?\d+$/.test(text)) return Number.parseInt(text, 10)
    return null
  }
  return null
}

function readJson(path) {
  try {
    return JSON.parse(readFileSync(path, 'utf8'))
  } catch {
    return null
  }
}

/** Local `YYYY-MM-DDTHH:MM:SS±HH:MM` (Python `datetime.now().astimezone().isoformat(timespec="seconds")`). */
function localIsoSeconds(now = new Date()) {
  const pad = (n) => String(n).padStart(2, '0')
  const offset = -now.getTimezoneOffset()
  const sign = offset >= 0 ? '+' : '-'
  const abs = Math.abs(offset)
  return `${now.getFullYear()}-${pad(now.getMonth() + 1)}-${pad(now.getDate())}`
    + `T${pad(now.getHours())}:${pad(now.getMinutes())}:${pad(now.getSeconds())}`
    + `${sign}${pad(Math.floor(abs / 60))}:${pad(abs % 60)}`
}

/** Same as Python `datetime.strptime(value, "%Y-%m-%d").timestamp()` (+86399 for end of day). */
function parseBound(value, endOfDay) {
  if (!value) return null
  const match = String(value).match(/^(\d{4})-(\d{1,2})-(\d{1,2})$/)
  if (!match) throw new Error(`时间格式无效: ${value}`)
  const year = Number(match[1])
  const month = Number(match[2])
  const day = Number(match[3])
  const date = new Date(year, month - 1, day,
    endOfDay ? 23 : 0, endOfDay ? 59 : 0, endOfDay ? 59 : 0, endOfDay ? 999 : 0)
  const valid = date.getFullYear() === year
    && date.getMonth() === month - 1
    && date.getDate() === day
  if (!valid) throw new Error(`时间格式无效: ${value}`)
  return toEpochSeconds(date)
}

export function windowFromQuery(query) {
  const q = asDict(query)
  const date = q.date || ''
  if (date) return [parseBound(date, false), parseBound(date, true)]
  return [parseBound(q.from || '', false), parseBound(q.to || '', true)]
}

export function tableName(username) {
  return 'Msg_' + createHash('md5').update(String(username)).digest('hex')
}

function openReadOnly(DatabaseSync, path) {
  return new DatabaseSync(path, { readOnly: true })
}

/**
 * Cache Msg_* table -> shard path so each shard is opened once per run.
 * Rotation can leave the same Msg_* table name in an older and a newer shard
 * (`message_0.db`, `message_5.db`): the newer shard holds the recent rows, so
 * like ChatStore.table_map() iterate sorted shards and let the later one win.
 */
function tableShardMap(work) {
  const key = resolve(String(work))
  const cached = TABLE_SHARDS.get(key)
  if (cached) return cached
  const mapping = new Map()
  const sqlite = loadSqlite()
  const DatabaseSync = sqlite?.DatabaseSync
  if (!DatabaseSync) return mapping
  let names = []
  try {
    names = readdirSync(join(key, 'message'))
      .filter((name) => /^message_.*\.db$/.test(name))
      .sort()
  } catch {
    names = []
  }
  for (const name of names) {
    const shard = join(key, 'message', name)
    let db
    try {
      db = openReadOnly(DatabaseSync, shard)
    } catch {
      continue
    }
    try {
      const rows = db.prepare(
        "select name from sqlite_master where type='table' and name like 'Msg_%'",
      ).all()
      for (const row of rows) {
        if (row && row.name) mapping.set(String(row.name), shard)
      }
    } catch {
      // unreadable shard: skip it like the Python audit
    } finally {
      try { db.close() } catch { /* ignore */ }
    }
  }
  TABLE_SHARDS.set(key, mapping)
  return mapping
}

/** Count messages in the decrypted work DB, grouped by base local_type. */
export function countPlain(work, username, since, until) {
  const table = tableName(username)
  const shard = tableShardMap(work).get(table)
  if (!shard) return { total: 0, byType: {} }
  const sqlite = loadSqlite()
  const DatabaseSync = sqlite?.DatabaseSync
  if (!DatabaseSync) return { total: 0, byType: {} }
  let db
  try {
    db = openReadOnly(DatabaseSync, shard)
  } catch {
    return { total: 0, byType: {} }
  }
  try {
    const conds = []
    const params = []
    if (since !== null && since !== undefined) {
      conds.push('create_time >= ?')
      params.push(since)
    }
    if (until !== null && until !== undefined) {
      conds.push('create_time <= ?')
      params.push(until)
    }
    const where = conds.length ? ' where ' + conds.join(' and ') : ''
    const rows = db.prepare(
      `select local_type, count(*) as n from "${table}"${where} group by local_type`,
    ).all(...params)
    let total = 0
    const byType = {}
    for (const row of rows) {
      const base = Number(row.local_type) >>> 0
      const n = Number(row.n) || 0
      byType[base] = (byType[base] || 0) + n
      total += n
    }
    return { total, byType }
  } catch {
    return { total: 0, byType: {} }
  } finally {
    try { db.close() } catch { /* ignore */ }
  }
}

/** Rows at the boundary second with local_id greater than the export edge. */
export function countBoundaryTail(work, username, boundary) {
  const table = tableName(username)
  const shard = tableShardMap(work).get(table)
  const b = asDict(boundary)
  const ts = toInt(b.createTime || 0) ?? 0
  const localId = toInt(b.localId || 0) ?? 0
  if (!shard || !ts) return 0
  const sqlite = loadSqlite()
  const DatabaseSync = sqlite?.DatabaseSync
  if (!DatabaseSync) return 0
  let db
  try {
    db = openReadOnly(DatabaseSync, shard)
  } catch {
    return 0
  }
  try {
    const row = db.prepare(
      `select count(*) as n from "${table}" where create_time = ? and local_id > ?`,
    ).get(ts, localId)
    return Number(row?.n) || 0
  } catch {
    return 0
  } finally {
    try { db.close() } catch { /* ignore */ }
  }
}

// ---------- message identity sets ----------

function pairKey(localId, serverId) {
  return `${localId}\u0000${serverId}`
}

function addPair(map, localId, serverId) {
  map.set(pairKey(localId, serverId), [localId, serverId])
}

function formatId(pair) {
  const [localId, serverId] = pair
  return serverId ? `${localId}:${serverId}` : String(localId)
}

function sortPairs(pairs) {
  return pairs.sort((a, b) => {
    if (a[0] !== b[0]) return a[0] - b[0]
    if (a[1] === b[1]) return 0
    return a[1] < b[1] ? -1 : 1
  })
}

function difference(map, other) {
  const out = []
  for (const [key, pair] of map) {
    if (!other.has(key)) out.push(pair)
  }
  return out
}

/** (localId, serverId) keys from the raw message JSON, within the window. */
export function rawIds(raw, since = null, until = null) {
  const ids = new Map()
  let invalid = 0
  for (const item of Array.isArray(raw) ? raw : []) {
    if (!item || typeof item !== 'object') {
      invalid += 1
      continue
    }
    const localId = toInt(item.localId)
    if (localId === null) {
      invalid += 1
      continue
    }
    let ts = null
    if (item.createTime !== null && item.createTime !== undefined) {
      ts = toInt(item.createTime)
      if (ts !== null && ((since !== null && ts < since) || (until !== null && ts > until))) {
        continue
      }
    }
    addPair(ids, localId, item.serverId ? String(item.serverId) : '')
  }
  return { ids, invalid }
}

/** (localId, serverId) keys from messages.jsonl. */
export function exportedIds(records) {
  const ids = new Map()
  let invalid = 0
  for (const record of Array.isArray(records) ? records : []) {
    if (!record || typeof record !== 'object') {
      invalid += 1
      continue
    }
    const localId = toInt(record.localId)
    if (localId === null) {
      invalid += 1
      continue
    }
    addPair(ids, localId, record.serverId ? String(record.serverId) : '')
  }
  return { ids, invalid }
}

function coverageBoundary(coverage) {
  const boundary = asDict(asDict(coverage).boundary)
  const ts = boundary.createTime
  const localId = boundary.localId
  if (ts === null || ts === undefined || localId === null || localId === undefined) return null
  const a = toInt(ts)
  const b = toInt(localId)
  if (a === null || b === null) return null
  return [a, b]
}

/** Fallback cursor from raw messages (may hide trailing losses). */
function rawMaxBoundary(raw, since = null, until = null) {
  let best = null
  for (const item of Array.isArray(raw) ? raw : []) {
    if (!item || typeof item !== 'object') continue
    if (item.createTime === null || item.createTime === undefined) continue
    if (item.localId === null || item.localId === undefined) continue
    const ts = toInt(item.createTime)
    const localId = toInt(item.localId)
    if (ts === null || localId === null) continue
    if ((since !== null && ts < since) || (until !== null && ts > until)) continue
    const key = [ts, localId]
    if (best === null || key[0] > best[0] || (key[0] === best[0] && key[1] > best[1])) {
      best = key
    }
  }
  return best
}

/** Fallback cursor from the bundle's generatedAt timestamp. */
function generatedBoundary(bundleDir) {
  const manifest = asDict(readJson(join(bundleDir, 'manifest.json')))
  const value = manifest.generatedAt || ''
  if (!value) return null
  const ms = Date.parse(String(value).replace('Z', '+00:00'))
  if (Number.isNaN(ms)) return null
  return [Math.trunc(ms / 1000), null]
}

/** Re-read the decrypted work DB and return the exact message-id set. */
export function sourceIds(work, username, since, until, limit = 0, boundary = null) {
  const table = tableName(username)
  const shard = tableShardMap(work).get(table)
  if (!shard) return { ids: new Map(), rows: 0 }
  const sqlite = loadSqlite()
  const DatabaseSync = sqlite?.DatabaseSync
  if (!DatabaseSync) return { ids: new Map(), rows: 0 }
  let db
  try {
    db = openReadOnly(DatabaseSync, shard)
  } catch {
    return { ids: new Map(), rows: 0 }
  }
  let rows
  try {
    const columns = new Map(db.prepare(`pragma table_info("${table}")`)
      .all().map((row) => [row.name, row]))
    const hasServer = columns.has('server_id')
    // server_id is a 64-bit message id that overflows a JS number (2^53):
    // read it as text (+ typeof so a numeric 0 still maps to "" like Python's
    // `str(server_id or "")`).
    const serverExpr = hasServer
      ? "cast(server_id as text) as server_text, typeof(server_id) as server_type"
      : "'' as server_text, 'null' as server_type"
    const conds = []
    const params = []
    if (since !== null && since !== undefined) {
      conds.push('create_time >= ?')
      params.push(since)
    }
    if (until !== null && until !== undefined) {
      conds.push('create_time <= ?')
      params.push(until)
    }
    if (boundary !== null && boundary !== undefined) {
      const [ts, localId] = boundary
      if (localId === null || localId === undefined) {
        conds.push('create_time <= ?')
        params.push(ts)
      } else {
        conds.push('(create_time < ? or (create_time = ? and local_id <= ?))')
        params.push(ts, ts, localId)
      }
    }
    const where = conds.length ? ' where ' + conds.join(' and ') : ''
    rows = db.prepare(
      `select local_id, ${serverExpr}, create_time from "${table}"${where}`,
    ).all(...params)
  } catch {
    return { ids: new Map(), rows: 0 }
  } finally {
    try { db.close() } catch { /* ignore */ }
  }
  rows.sort((a, b) => {
    const tb = Number(b.create_time) || 0
    const ta = Number(a.create_time) || 0
    if (tb !== ta) return tb - ta
    return (Number(b.local_id) || 0) - (Number(a.local_id) || 0)
  })
  const lim = toInt(limit) ?? 0
  if (lim && lim > 0) rows = rows.slice(0, lim)
  const ids = new Map()
  for (const row of rows) {
    const localId = toInt(row.local_id)
    if (localId === null) continue
    let serverId = row.server_text === null || row.server_text === undefined
      ? '' : String(row.server_text)
    if (row.server_type === 'integer' && serverId === '0') serverId = ''
    addPair(ids, localId, serverId)
  }
  return { ids, rows: rows.length }
}

/** Compare source DB, raw JSON, and exported JSONL by message identity. */
export function deepCheck(bundleDir, targetId, query, workDir, records, raw, coverage, skipped) {
  const [since, until] = windowFromQuery(query)
  const limit = toInt(asDict(query).limit || 0) ?? 0

  let boundary = coverageBoundary(coverage)
  let boundarySource = 'raw-coverage'
  const reliable = boundary !== null
  if (boundary === null) {
    boundary = rawMaxBoundary(raw, since, until)
    boundarySource = 'raw-max'
  }
  if (boundary === null) {
    boundary = generatedBoundary(bundleDir)
    boundarySource = 'generatedAt'
  }

  let sourceSet
  let sourceRows
  try {
    const result = sourceIds(workDir, targetId, since, until, limit, boundary)
    sourceSet = result.ids
    sourceRows = result.rows
  } catch (err) {
    return { available: true, ok: false, error: err?.message ? String(err.message) : String(err) }
  }

  const rawSet = rawIds(raw, since, until)
  const expSet = exportedIds(records)

  const missing = difference(sourceSet, rawSet.ids)
  const extra = difference(rawSet.ids, sourceSet)
  const exportedNotRaw = difference(expSet.ids, rawSet.ids)
  const rawNotExported = difference(rawSet.ids, expSet.ids)

  const requestedTypes = Array.isArray(asDict(query).types) ? asDict(query).types : []
  const typeMismatch = []
  if (requestedTypes.length && !requestedTypes.includes('all')) {
    const allowed = new Set(requestedTypes)
    for (const record of Array.isArray(records) ? records : []) {
      const kind = record?.type
      if (kind && !allowed.has(kind)) {
        typeMismatch.push(record.id || formatId([record.localId, record.serverId ? String(record.serverId) : '']))
      }
    }
  }

  const checks = {
    sourceIdsMatchRaw: missing.length === 0 && extra.length === 0,
    exportedIdsInRaw: exportedNotRaw.length === 0,
    rawNotExportedMatchesSkipped: rawNotExported.length === skipped,
    idsAvailable: rawSet.invalid === 0 && expSet.invalid === 0,
    typesMatchQuery: typeMismatch.length === 0,
  }
  return {
    available: true,
    ok: Object.values(checks).every(Boolean),
    boundary: {
      createTime: boundary ? boundary[0] : null,
      localId: boundary ? boundary[1] : null,
      source: boundarySource,
      reliable,
    },
    source: { messages: sourceSet.size, rows: sourceRows },
    raw: { messages: rawSet.ids.size, withoutIds: rawSet.invalid },
    export: {
      messages: expSet.ids.size,
      withoutIds: expSet.invalid,
      skippedByType: skipped,
    },
    checks,
    missingCount: missing.length,
    missingIds: sortPairs(missing).slice(0, 20).map(formatId),
    extraCount: extra.length,
    extraIds: sortPairs(extra).slice(0, 20).map(formatId),
    exportedNotInRawCount: exportedNotRaw.length,
    exportedNotInRaw: sortPairs(exportedNotRaw).slice(0, 20).map(formatId),
    rawNotExportedCount: rawNotExported.length,
    typeMismatchCount: typeMismatch.length,
    typeMismatch: typeMismatch.slice(0, 20),
  }
}

export function readJsonl(path) {
  const rows = []
  try {
    const text = readFileSync(path, 'utf8')
    for (const rawLine of text.split('\n')) {
      const line = rawLine.trim()
      if (line) rows.push(JSON.parse(line))
    }
  } catch {
    return null
  }
  return rows
}

/** The raw weflow JSON (pre type-filter) and its coverage block. */
export function rawMessages(bundleDir, targetId) {
  const rawDir = join(bundleDir, 'raw')
  const candidates = [join(rawDir, `${targetId}_messages.json`)]
  try {
    for (const name of readdirSync(rawDir).filter((n) => n.endsWith('_messages.json')).sort()) {
      candidates.push(join(rawDir, name))
    }
  } catch {
    // no raw/ directory
  }
  for (const path of candidates) {
    const data = readJson(path)
    if (data && typeof data === 'object' && !Array.isArray(data) && Array.isArray(data.messages)) {
      return { messages: data.messages, coverage: asDict(data.coverage), file: basename(path) }
    }
    if (Array.isArray(data)) {
      return { messages: data, coverage: {}, file: basename(path) }
    }
  }
  return { messages: null, coverage: {}, file: '' }
}

function mediaPaths(record) {
  const media = asDict(record?.media)
  const out = []
  for (const key of ['image', 'file', 'video', 'voice', 'sticker', 'poster']) {
    if (media[key]) out.push([key, media[key]])
  }
  return out
}

/** Audit one bundle directory against the work DB (work/ mode). */
export function auditBundle(bundleDir, bundle, query, mode) {
  const target = asDict(bundle?.target)
  const targetId = target.id || ''
  const q = asDict(query)
  const [since, until] = windowFromQuery(q)
  const modeObj = asDict(mode)
  if (modeObj.kind !== 'work') {
    throw new Error('legacy weflow audit is not supported in the Node audit; use wechat-audit.py')
  }

  const rawInfo = rawMessages(bundleDir, targetId)
  const raw = rawInfo.messages
  const coverage = rawInfo.coverage
  const rawFile = rawInfo.file
  const boundary = asDict(coverage.boundary)
  let boundaryTail = 0
  let effectiveUntil = until
  let boundaryTolerance = { used: false, tail: 0, until: null }
  const boundaryTsRaw = toInt(boundary.createTime || 0) ?? 0
  if (boundaryTsRaw > 0 && boundary.reliable !== false) {
    const boundaryTs = boundaryTsRaw
    if (until === null || boundaryTs <= until) {
      effectiveUntil = boundaryTs
      boundaryTail = countBoundaryTail(modeObj.workDir, targetId, boundary)
      boundaryTolerance = { used: true, tail: boundaryTail, until: boundaryTs }
    }
  }

  let dbCount = null
  let dbByType = {}
  let error = ''
  try {
    const counted = countPlain(modeObj.workDir, targetId, since, effectiveUntil)
    dbCount = counted.total
    dbByType = counted.byType
    if (boundaryTail) dbCount = Math.max(0, (dbCount || 0) - boundaryTail)
  } catch (err) {
    error = err?.message ? String(err.message) : String(err)
  }

  let records = readJsonl(join(bundleDir, 'messages.jsonl'))
  if (records === null) records = []

  let rawCount = raw !== null ? raw.length : null
  const exported = records.length
  const skipped = toInt(asDict(bundle?.stats).skippedByType || 0) ?? 0
  // An empty time range legitimately has no raw JSON file: weflow-cli returns
  // "未找到消息" and the orchestrator writes no messages file. If the DB also
  // has no rows and nothing was exported, that is complete, not missing.
  if (raw === null && dbCount === 0 && exported === 0 && skipped === 0) rawCount = 0

  const duplicateIds = []
  const seen = new Set()
  let outside = 0
  const brokenMedia = []
  for (const record of records) {
    const rid = record?.id ?? null
    if (seen.has(rid)) duplicateIds.push(rid)
    seen.add(rid)
    const ts = record?.timestamp
    if (ts !== null && ts !== undefined
      && ((since !== null && ts < since) || (until !== null && ts > until))) {
      outside += 1
    }
    for (const [kind, rel] of mediaPaths(record)) {
      const relPath = typeof rel === 'string' ? rel : String(rel)
      const resolvedPath = isAbsolute(relPath) ? relPath : join(bundleDir, relPath)
      if (!isFile(resolvedPath)) brokenMedia.push({ id: rid, kind, path: rel })
    }
  }

  const chainOk = rawCount !== null && (exported + skipped === rawCount)
  const sourceOk = dbCount !== null && rawCount !== null && dbCount === rawCount

  let deep = null
  if (modeObj.deep) {
    deep = deepCheck(bundleDir, targetId, q, modeObj.workDir, records, raw, coverage, skipped)
  }

  const clean = Boolean(
    !error
    && rawCount !== null
    && dbCount !== null
    && chainOk && sourceOk
    && duplicateIds.length === 0 && outside === 0
    && coverage.mayHaveMore !== true
    && (deep === null || Boolean(deep.ok))
  )

  const checks = {
    sourceMatchesRaw: sourceOk,
    duplicateIds: duplicateIds.slice(0, 20),
    outsideWindow: outside,
    brokenMedia: brokenMedia.slice(0, 50),
    brokenMediaCount: brokenMedia.length,
    coverageMayHaveMore: coverage.mayHaveMore === true,
    boundaryTolerance,
  }
  if (deep !== null) {
    checks.sourceIdsMatchRaw = Boolean(deep.checks?.sourceIdsMatchRaw)
  }

  const dbByTypeOut = {}
  for (const typeKey of Object.keys(dbByType).map(Number).sort((a, b) => a - b)) {
    dbByTypeOut[String(typeKey)] = dbByType[typeKey]
  }

  return {
    target: { id: targetId, name: target.name || targetId },
    query: { from: q.from || q.date || null, to: q.to || q.date || null },
    source: {
      kind: modeObj.kind,
      dbMessages: dbCount,
      dbByType: dbByTypeOut,
      rawMessages: rawCount,
      rawFile,
      coverage,
      error: error || null,
    },
    export: {
      exportedMessages: exported,
      skippedByType: skipped,
      chainMatchesRaw: chainOk,
    },
    checks,
    deep,
    complete: clean,
  }
}

function pyTruthyDict(value) {
  if (!value || typeof value !== 'object') return Boolean(value)
  if (Array.isArray(value)) return value.length > 0
  return Object.keys(value).length > 0
}

export function loadBundles(output) {
  const root = resolve(String(output))
  const manifest = readJson(join(root, 'manifest.json'))
  if (!manifest || typeof manifest !== 'object' || Array.isArray(manifest)
    || !Array.isArray(manifest.bundles)) {
    throw new Error(`不是有效的导出目录（缺少 manifest.json/bundles）: ${root}`)
  }
  const bundles = []
  for (const entry of manifest.bundles) {
    const item = asDict(entry)
    const dir = String(item.dir || '')
    const bundleDir = join(root, dir)
    const bundleManifest = asDict(readJson(join(bundleDir, 'manifest.json')))
    const query = pyTruthyDict(bundleManifest.query)
      ? bundleManifest.query
      : (pyTruthyDict(manifest.query) ? manifest.query : {})
    bundles.push({ bundleDir, entry: item, query })
  }
  return { manifest, bundles }
}

/**
 * Run the work/-mode audit and build the same report / text as
 * `wechat-audit.py --output <output> --work-dir <workDir> [--deep] [--json]`.
 *
 * Returns `{ exitCode, stdout, report?, error? }`:
 *  - exitCode 0 complete, 5 incomplete, 1 invalid export directory (error set)
 */
export function runWorkAudit(options = {}) {
  const outputPath = resolve(String(options.output || ''))
  const workPath = resolve(String(options.workDir || ''))
  const deep = Boolean(options.deep)
  const json = Boolean(options.json)

  let manifest
  let bundles
  try {
    const loaded = loadBundles(outputPath)
    manifest = loaded.manifest
    bundles = loaded.bundles
  } catch (err) {
    return { exitCode: 1, stdout: '', error: err?.message ? String(err.message) : String(err) }
  }

  const mode = { kind: 'work', workDir: workPath, deep }
  const results = bundles.map(({ bundleDir, entry, query }) => auditBundle(bundleDir, entry, query, mode))

  const totals = {
    targets: results.length,
    completeTargets: results.filter((item) => item.complete).length,
    dbMessages: results.reduce((sum, item) => sum + (item.source.dbMessages || 0), 0),
    rawMessages: results.reduce((sum, item) => sum + (item.source.rawMessages || 0), 0),
    exportedMessages: results.reduce((sum, item) => sum + item.export.exportedMessages, 0),
    skippedByType: results.reduce((sum, item) => sum + item.export.skippedByType, 0),
    brokenMedia: results.reduce((sum, item) => sum + item.checks.brokenMediaCount, 0),
    duplicateIds: results.reduce((sum, item) => sum + item.checks.duplicateIds.length, 0),
    outsideWindow: results.reduce((sum, item) => sum + item.checks.outsideWindow, 0),
  }
  const success = results.every((item) => item.complete)
  let deepTotals = null
  if (deep) {
    deepTotals = {
      checkedTargets: results.length,
      missingIds: results.reduce((sum, item) => sum + ((item.deep || {}).missingCount || 0), 0),
      extraIds: results.reduce((sum, item) => sum + ((item.deep || {}).extraCount || 0), 0),
      exportedNotInRaw: results.reduce(
        (sum, item) => sum + ((item.deep || {}).exportedNotInRawCount || 0), 0),
      typeMismatch: results.reduce(
        (sum, item) => sum + ((item.deep || {}).typeMismatchCount || 0), 0),
    }
  }
  const report = {
    schema: 'wechat-export-audit/v1',
    generatedAt: localIsoSeconds(),
    output: outputPath,
    query: manifest.query ?? null,
    success,
    totals,
    deep: deepTotals,
    targets: results,
  }
  try {
    writeFileSync(join(outputPath, 'audit.json'), JSON.stringify(report, null, 2), 'utf8')
  } catch {
    // best effort, like the Python audit
  }

  let stdout
  if (json) {
    stdout = JSON.stringify(report, null, 2) + '\n'
  } else {
    const lines = []
    lines.push(`完整性校验：${totals.completeTargets}/${totals.targets} 个会话通过`)
    lines.push(`  数据库消息 ${totals.dbMessages}，原始 ${totals.rawMessages}，`
      + `导出 ${totals.exportedMessages}，按类型跳过 ${totals.skippedByType}`)
    if (deepTotals !== null) {
      lines.push(`  深度对账：源库缺 ${deepTotals.missingIds} 条，`
        + `源库多 ${deepTotals.extraIds} 条，`
        + `导出不在原始 ${deepTotals.exportedNotInRaw} 条，`
        + `类型不符 ${deepTotals.typeMismatch} 条`)
    }
    const problems = results.filter((item) => !item.complete)
    for (const item of problems) {
      const source = item.source
      const checks = item.checks
      const deepItem = item.deep || {}
      const reasons = []
      if (source.error) reasons.push(`读库失败: ${source.error}`)
      if (source.dbMessages !== null && source.rawMessages !== null
        && source.dbMessages !== source.rawMessages) {
        reasons.push(`库 ${source.dbMessages} ≠ 原始 ${source.rawMessages}`)
      }
      if (!item.export.chainMatchesRaw) reasons.push('导出+跳过 ≠ 原始')
      if (checks.duplicateIds.length) reasons.push(`重复 id ${checks.duplicateIds.length} 个`)
      if (checks.outsideWindow) reasons.push(`时间窗外 ${checks.outsideWindow} 条`)
      if (checks.coverageMayHaveMore) reasons.push('coverage.mayHaveMore=true')
      if (deepItem.error) reasons.push(`深度对账失败: ${deepItem.error}`)
      if (deepItem.missingCount) reasons.push(`源库 ${deepItem.missingCount} 条不在原始 JSON`)
      if (deepItem.extraCount) reasons.push(`原始 JSON ${deepItem.extraCount} 条不在源库`)
      if (deepItem.exportedNotInRawCount) {
        reasons.push(`导出 ${deepItem.exportedNotInRawCount} 条不在原始 JSON`)
      }
      const deepChecks = deepItem.checks || {}
      if (item.deep && !deepChecks.rawNotExportedMatchesSkipped) {
        reasons.push('原始未导出条数 ≠ 按类型跳过条数')
      }
      if (item.deep && !deepChecks.typesMatchQuery) {
        reasons.push(`导出类型与 --types 不符 ${deepItem.typeMismatchCount || 0} 条`)
      }
      if (item.deep && !deepChecks.idsAvailable) {
        reasons.push('原始/导出缺少 localId/serverId，无法深度对账')
      }
      lines.push(`  ✗ ${item.target.name}: ${reasons.join('；') || '不完整'}`)
    }
    if (totals.brokenMedia) {
      lines.push(`  提醒：导出 JSONL 引用了 ${totals.brokenMedia} 个磁盘上不存在的媒体文件`)
    }
    const unreliable = results.filter((item) => item.deep?.boundary?.reliable === false)
    if (deepTotals !== null && unreliable.length) {
      lines.push(`  提醒：${unreliable.length} 个会话的深度边界来自兜底值，`
        + '尾部消息可能漏检；重新导出可写入 coverage.boundary')
    }
    lines.push(`  报告: ${join(outputPath, 'audit.json')}`)
    stdout = lines.join('\n') + '\n'
  }
  return { exitCode: success ? 0 : 5, stdout, report, error: '' }
}
