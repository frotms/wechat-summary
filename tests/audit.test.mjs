import test from 'node:test'
import assert from 'node:assert/strict'
import { createHash } from 'node:crypto'
import { existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { DatabaseSync } from 'node:sqlite'
import {
  auditBundle, clearAuditCache, deepCheck, rawIds, rawMessages, readJsonl,
  runWorkAudit, tableName, windowFromQuery,
} from '../scripts/lib/audit.mjs'

// Fixed local-time window: tests build rows relative to this day.
const DAY = Math.floor(new Date(2026, 0, 5, 0, 0, 0).getTime() / 1000)
const QUERY = { date: '2026-01-05' }

function writeJson(path, value) {
  mkdirSync(join(path, '..'), { recursive: true })
  writeFileSync(path, JSON.stringify(value), 'utf8')
}

function makeExport(root, {
  target, rows, exported, skipped = 0, query = QUERY, rawRows = null,
  boundary = 'db-max', generatedAt = null, path = '.',
}) {
  const normalized = rows.map((row) => (
    row.length === 4 ? row : [row[0], '', row[1], row[2]]
  ))
  const rawSource = rawRows === null ? normalized : rawRows.map((row) => (
    row.length === 4 ? row : [row[0], '', row[1], row[2]]
  ))
  // SQLite stores 64-bit server_id values as integers when they look numeric,
  // so bind them as BigInt to mirror the real DB (and test the overflow path).
  const bindServer = (value) => (/^\d+$/.test(String(value)) ? BigInt(value) : String(value))
  const base = join(root, path)
  const work = join(base, 'work')
  mkdirSync(join(work, 'message'), { recursive: true })
  const table = tableName(target)
  const db = new DatabaseSync(join(work, 'message', 'message_0.db'))
  db.exec(`create table "${table}" (local_id integer, server_id text, local_type integer, create_time integer)`)
  const insert = db.prepare(`insert into "${table}" (local_id, server_id, local_type, create_time) values (?, ?, ?, ?)`)
  for (const row of normalized) insert.run(row[0], bindServer(row[1]), row[2], row[3])
  db.close()

  let bound = boundary
  if (boundary === 'db-max') {
    bound = normalized.reduce((best, row) => {
      const key = [row[3], row[0]]
      if (!best || key[0] > best[0] || (key[0] === best[0] && key[1] > best[1])) return key
      return best
    }, null)
  }

  const output = join(base, 'out')
  const bundleDir = join(output, 'bundle')
  const targetObj = { id: target, name: '测试会话' }
  const bundleManifest = { query }
  if (generatedAt) bundleManifest.generatedAt = generatedAt
  writeJson(join(bundleDir, 'manifest.json'), bundleManifest)
  writeJson(join(output, 'manifest.json'), {
    query,
    bundles: [{ dir: 'bundle', target: targetObj, stats: { skippedByType: skipped } }],
  })
  const raw = rawSource.map(([localId, serverId, _t, createTime]) => ({ localId, serverId, createTime }))
  const coverage = { mayHaveMore: false }
  if (bound) coverage.boundary = { createTime: bound[0], localId: bound[1] }
  writeJson(join(bundleDir, 'raw', `${target}_messages.json`), { messages: raw, coverage })
  writeFileSync(
    join(bundleDir, 'messages.jsonl'),
    exported.map((record) => JSON.stringify(record)).join('\n') + (exported.length ? '\n' : ''),
    'utf8',
  )
  return { output, bundleDir, targetObj, work }
}

function withRoot(fn) {
  const root = mkdtempSync(join(tmpdir(), 'wechat-audit-'))
  clearAuditCache()
  try {
    return fn(root)
  } finally {
    rmSync(root, { recursive: true, force: true })
    clearAuditCache()
  }
}

/** Work dir beside the bundle: <base>/out/bundle -> <base>/work. */
function workOf(bundleDir) {
  return join(bundleDir, '..', '..', 'work')
}

function deepFor(root, bundleDir, target, query, skipped = 0) {
  const records = readJsonl(join(bundleDir, 'messages.jsonl'))
  const { messages: raw, coverage } = rawMessages(bundleDir, target)
  return deepCheck(bundleDir, target, query, workOf(bundleDir), records, raw, coverage, skipped)
}

test('windowFromQuery parses date and from/to as local day bounds', () => {
  assert.deepEqual(windowFromQuery({ date: '2026-01-05' }), [DAY, DAY + 86399])
  assert.deepEqual(windowFromQuery({ from: '2026-01-05', to: '2026-01-06' }), [DAY, DAY + 86399 + 86400])
  assert.deepEqual(windowFromQuery({}), [null, null])
  assert.equal(tableName('123@chatroom'), 'Msg_' + createHash('md5').update('123@chatroom').digest('hex'))
})

test('complete chain passes', () => withRoot((root) => {
  const target = '123@chatroom'
  const rows = [[1, 1, DAY + 10], [2, 3, DAY + 20], [3, 1, DAY + 30]]
  const exported = [
    { id: `1:${DAY + 10}`, timestamp: DAY + 10, media: {} },
    { id: `3:${DAY + 30}`, timestamp: DAY + 30, media: {} },
  ]
  const { bundleDir, targetObj } = makeExport(root, { target, rows, exported, skipped: 1 })
  const result = auditBundle(bundleDir,
    { target: targetObj, stats: { skippedByType: 1 } },
    QUERY, { kind: 'work', workDir: join(root, 'work') })
  assert.equal(result.source.dbMessages, 3)
  assert.equal(result.source.rawMessages, 3)
  assert.equal(result.export.exportedMessages, 2)
  assert.equal(result.export.skippedByType, 1)
  assert.equal(result.export.chainMatchesRaw, true)
  assert.equal(result.checks.sourceMatchesRaw, true)
  assert.equal(result.complete, true)
  assert.deepEqual(result.query, { from: '2026-01-05', to: '2026-01-05' })
  assert.deepEqual(result.source.dbByType, { '1': 2, '3': 1 })
}))

test('rotated shard with same table name uses the newest shard', () => withRoot((root) => {
  const target = '123@chatroom'
  const rows = [[1, 1, DAY + 10], [2, 3, DAY + 20]]
  const exported = [
    { id: `1:${DAY + 10}`, timestamp: DAY + 10, media: {} },
    { id: `2:${DAY + 20}`, timestamp: DAY + 20, media: {} },
  ]
  const { bundleDir, targetObj } = makeExport(root, { target, rows, exported })
  const table = tableName(target)
  const old = new DatabaseSync(join(root, 'work', 'message', 'message_0.db'))
  old.exec(`delete from "${table}" where local_id != 1`)
  old.close()
  const newer = new DatabaseSync(join(root, 'work', 'message', 'message_5.db'))
  newer.exec(`create table "${table}" (local_id integer, server_id text, local_type integer, create_time integer)`)
  const insert = newer.prepare(`insert into "${table}" values (?, '', ?, ?)`)
  for (const [localId, localType, createTime] of rows) insert.run(localId, localType, createTime)
  newer.close()
  clearAuditCache()
  const result = auditBundle(bundleDir,
    { target: targetObj, stats: { skippedByType: 0 } },
    QUERY, { kind: 'work', workDir: join(root, 'work') })
  assert.equal(result.source.dbMessages, 2)
  assert.equal(result.checks.sourceMatchesRaw, true)
  assert.equal(result.complete, true)
}))

test('missing exported row and DB/raw mismatch are incomplete', () => withRoot((root) => {
  const target = '123@chatroom'
  const rows = [[1, 1, DAY + 10], [2, 1, DAY + 20]]
  const exported = [{ id: `1:${DAY + 10}`, timestamp: DAY + 10, media: {} }]
  const { bundleDir, targetObj } = makeExport(root, { target, rows, exported })
  const mode = { kind: 'work', workDir: join(root, 'work') }
  const missing = auditBundle(bundleDir, { target: targetObj, stats: { skippedByType: 0 } }, QUERY, mode)
  assert.equal(missing.complete, false)
  assert.equal(missing.export.chainMatchesRaw, false)

  // Raw JSON only has one message although the DB has two.
  writeJson(join(bundleDir, 'raw', `${target}_messages.json`), {
    messages: [{ localId: 1, createTime: DAY + 10 }],
    coverage: { mayHaveMore: false },
  })
  const mismatch = auditBundle(bundleDir, { target: targetObj, stats: { skippedByType: 0 } }, QUERY, mode)
  assert.equal(mismatch.complete, false)
  assert.equal(mismatch.checks.sourceMatchesRaw, false)
}))

test('outside window, duplicate ids and broken media are flagged', () => withRoot((root) => {
  const target = '123@chatroom'
  const rows = [[1, 1, DAY + 10]]
  const exported = [
    { id: `1:${DAY + 10}`, timestamp: DAY + 10, media: { image: 'media/images/missing.jpg' } },
    { id: `1:${DAY + 10}`, timestamp: DAY + 864000, media: {} },
  ]
  const { bundleDir, targetObj } = makeExport(root, { target, rows, exported })
  const result = auditBundle(bundleDir,
    { target: targetObj, stats: { skippedByType: 0 } },
    QUERY, { kind: 'work', workDir: join(root, 'work') })
  assert.equal(result.checks.outsideWindow, 1)
  assert.equal(result.checks.duplicateIds.length, 1)
  assert.equal(result.checks.brokenMediaCount, 1)
  assert.deepEqual(result.checks.brokenMedia[0], {
    id: `1:${DAY + 10}`, kind: 'image', path: 'media/images/missing.jpg',
  })
  assert.equal(result.complete, false)
}))

test('boundary tolerance excludes the same-second tail', () => withRoot((root) => {
  const target = '123@chatroom'
  const rows = [[1, 's1', 1, DAY + 10], [2, 's2', 1, DAY + 10], [3, 's3', 1, DAY + 20]]
  const rawRows = [rows[0]]
  const exported = [{ id: `1:${DAY + 10}`, localId: 1, serverId: 's1', type: 'text', timestamp: DAY + 10, media: {} }]
  const { bundleDir, targetObj } = makeExport(root, {
    target, rows, exported, skipped: 0, rawRows, boundary: [DAY + 10, 1],
  })
  const result = auditBundle(bundleDir,
    { target: targetObj, stats: { skippedByType: 0 } },
    QUERY, { kind: 'work', workDir: join(root, 'work') })
  assert.equal(result.complete, true)
  assert.equal(result.source.dbMessages, 1)
  assert.deepEqual(result.checks.boundaryTolerance, { used: true, tail: 1, until: DAY + 10 })
}))

test('deep check reconciles exact (local_id, server_id) including 64-bit server ids', () => withRoot((root) => {
  const target = '123@chatroom'
  // 64-bit server ids exceed Number.MAX_SAFE_INTEGER; the DB stores them as
  // integers and the raw JSON carries them as strings.
  const big1 = '5915251118026344787'
  const big2 = '8827796256089787741'
  const rows = [[1, big1, 1, DAY + 10], [2, big2, 3, DAY + 20], [3, 's3', 1, DAY + 30]]
  const exported = [
    { id: `1:${DAY + 10}`, localId: 1, serverId: big1, type: 'text', timestamp: DAY + 10, media: {} },
    { id: `3:${DAY + 30}`, localId: 3, serverId: 's3', type: 'text', timestamp: DAY + 30, media: {} },
  ]
  const query = { date: '2026-01-05', types: ['text'] }
  const { bundleDir, targetObj } = makeExport(root, { target, rows, exported, skipped: 1, query })
  const result = auditBundle(bundleDir,
    { target: targetObj, stats: { skippedByType: 1 } },
    query, { kind: 'work', workDir: join(root, 'work'), deep: true })
  assert.equal(result.complete, true)
  assert.equal(result.checks.sourceIdsMatchRaw, true)
  assert.equal(result.deep.ok, true)
  assert.equal(result.deep.checks.sourceIdsMatchRaw, true)
  assert.equal(result.deep.checks.exportedIdsInRaw, true)
  assert.equal(result.deep.checks.rawNotExportedMatchesSkipped, true)
  assert.equal(result.deep.source.messages, 3)
  assert.equal(result.deep.raw.messages, 3)
  assert.equal(result.complete, true)
}))

test('integer server_id stored as bigint in SQLite is read exactly', () => withRoot((root) => {
  const target = '123@chatroom'
  const big = '5915251118026344787'
  const work = join(root, 'work')
  mkdirSync(join(work, 'message'), { recursive: true })
  const table = tableName(target)
  const db = new DatabaseSync(join(work, 'message', 'message_0.db'))
  db.exec(`create table "${table}" (local_id integer, server_id integer, local_type integer, create_time integer)`)
  db.prepare(`insert into "${table}" values (?, ?, 1, ?)`).run(1, BigInt(big), DAY + 10)
  db.close()
  const { ids } = rawIds([{ localId: 1, serverId: big, createTime: DAY + 10 }])
  assert.equal(ids.has(`1\u0000${big}`), true)
  const deep = deepCheck(join(root, 'no-bundle'), target, QUERY, work,
    [{ id: `1:${DAY + 10}`, localId: 1, serverId: big, type: 'text', timestamp: DAY + 10, media: {} }],
    [{ localId: 1, serverId: big, createTime: DAY + 10 }],
    { boundary: { createTime: DAY + 10, localId: 1 } }, 0)
  // sourceIds must read the bigint server_id without throwing on overflow.
  assert.equal(deep.ok, true)
  assert.equal(deep.source.messages, 1)
  assert.equal(deep.raw.messages, 1)
}))

test('count and source ids treat integer 0 server_id as empty', () => withRoot((root) => {
  const target = '123@chatroom'
  const work = join(root, 'work')
  mkdirSync(join(work, 'message'), { recursive: true })
  const table = tableName(target)
  const db = new DatabaseSync(join(work, 'message', 'message_0.db'))
  db.exec(`create table "${table}" (local_id integer, server_id integer, local_type integer, create_time integer)`)
  db.prepare(`insert into "${table}" values (?, ?, ?, ?)`).run(1, 0, 1, DAY + 10)
  db.close()
  const deep = deepCheck(join(root, 'no-bundle'), target, QUERY, work,
    [{ id: `1:${DAY + 10}`, localId: 1, serverId: '', type: 'text', timestamp: DAY + 10, media: {} }],
    [{ localId: 1, serverId: '', createTime: DAY + 10 }],
    { boundary: { createTime: DAY + 10, localId: 1 } }, 0)
  assert.equal(deep.ok, true)
}))

test('deep check catches count-equal swap, missing trailing message and type mismatch', () => withRoot((root) => {
  const target = '123@chatroom'
  const query = { date: '2026-01-05', types: ['text'] }

  // Counts all match but the exported id is not in the raw JSON.
  const rows1 = [[1, 's1', 1, DAY + 10], [2, 's2', 1, DAY + 20]]
  const exported1 = [{ id: `99:${DAY + 10}`, localId: 99, serverId: 's99', type: 'text', timestamp: DAY + 10, media: {} }]
  const swap = makeExport(root, { target, rows: rows1, exported: exported1, skipped: 1, query, path: 'swap' })
  clearAuditCache()
  const swapResult = auditBundle(swap.bundleDir,
    { target: swap.targetObj, stats: { skippedByType: 1 } },
    query, { kind: 'work', workDir: swap.work, deep: true })
  assert.equal(swapResult.checks.sourceMatchesRaw, true)
  assert.equal(swapResult.export.chainMatchesRaw, true)
  assert.equal(swapResult.deep.checks.exportedIdsInRaw, false)
  assert.equal(swapResult.deep.exportedNotInRawCount, 1)
  assert.equal(swapResult.complete, false)
}))

test('deep check detects a missing trailing message and respects the boundary', () => withRoot((root) => {
  const target = '123@chatroom'
  const query = { date: '2026-01-05', types: ['text'] }
  const rows = [[1, 's1', 1, DAY + 10], [2, 's2', 1, DAY + 20]]
  const exported = [{ id: `1:${DAY + 10}`, localId: 1, serverId: 's1', type: 'text', timestamp: DAY + 10, media: {} }]

  // Raw only has the first row; boundary says id 2 arrived after export.
  const pinned = makeExport(root, {
    target, rows, exported, skipped: 0, query, rawRows: [rows[0]], boundary: [DAY + 10, 1], path: 'pinned',
  })
  const deepPinned = deepFor(root, pinned.bundleDir, target, query)
  assert.equal(deepPinned.ok, true)
  assert.equal(deepPinned.boundary.source, 'raw-coverage')
  assert.equal(deepPinned.source.messages, 1)

  // Boundary covers both rows but the raw JSON only has the first one.
  const loose = makeExport(root, {
    target, rows, exported, skipped: 0, query, rawRows: [rows[0]], boundary: 'db-max', path: 'loose',
  })
  const deepLoose = deepFor(root, loose.bundleDir, target, query)
  assert.equal(deepLoose.checks.sourceIdsMatchRaw, false)
  assert.equal(deepLoose.missingCount, 1)
  assert.deepEqual(deepLoose.missingIds, ['2:s2'])
}))

test('deep check: limit, generatedAt fallback, type mismatch and missing ids', () => withRoot((root) => {
  const target = '123@chatroom'
  const query = { date: '2026-01-05', types: ['text'], limit: 1 }
  const rows = [[1, 's1', 1, DAY + 10], [2, 's2', 1, DAY + 20]]
  const exported2 = [{ id: `2:${DAY + 20}`, localId: 2, serverId: 's2', type: 'text', timestamp: DAY + 20, media: {} }]
  const limited = makeExport(root, {
    target, rows, exported: exported2, skipped: 0, query, rawRows: [rows[1]], boundary: [DAY + 20, 2], path: 'limited',
  })
  const deepLimit = deepFor(root, limited.bundleDir, target, query)
  assert.equal(deepLimit.ok, true)
  assert.equal(deepLimit.source.messages, 1)

  const generated = new Date((DAY + 5) * 1000).toISOString()
  const fb = makeExport(root, {
    target, rows: [[1, 's1', 1, DAY + 10]], exported: [], skipped: 0,
    query: { date: '2026-01-05', types: ['text'] }, rawRows: [], boundary: null, generatedAt: generated, path: 'fb',
  })
  const deepFb = deepFor(root, fb.bundleDir, target, { date: '2026-01-05', types: ['text'] })
  assert.equal(deepFb.ok, true)
  assert.equal(deepFb.boundary.source, 'generatedAt')
  assert.equal(deepFb.boundary.reliable, false)

  // Old exports without localId/serverId: report idsAvailable=false.
  const noIds = makeExport(root, {
    target, rows: [[1, 's1', 1, DAY + 10]],
    exported: [{ id: `1:${DAY + 10}`, type: 'text', timestamp: DAY + 10, media: {} }],
    skipped: 0, query: { date: '2026-01-05', types: ['text'] }, path: 'noids',
  })
  const deepNoIds = deepFor(root, noIds.bundleDir, target, { date: '2026-01-05', types: ['text'] })
  assert.equal(deepNoIds.checks.idsAvailable, false)
  assert.equal(deepNoIds.ok, false)
}))

test('deep check flags exported type outside the requested --types', () => withRoot((root) => {
  const target = '123@chatroom'
  const rows = [[1, 's1', 1, DAY + 10], [2, 's2', 3, DAY + 20]]
  const exported = [{ id: `2:${DAY + 20}`, localId: 2, serverId: 's2', type: 'image', timestamp: DAY + 20, media: {} }]
  const query = { date: '2026-01-05', types: ['text'] }
  const { bundleDir } = makeExport(root, { target, rows, exported, skipped: 1, query })
  const deep = deepFor(root, bundleDir, target, query, 1)
  assert.equal(deep.checks.typesMatchQuery, false)
  assert.equal(deep.typeMismatchCount, 1)
  assert.deepEqual(deep.typeMismatch, [`2:${DAY + 20}`])
  assert.equal(deep.ok, false)
}))

test('runWorkAudit writes audit.json and exits 5 for incomplete bundles', () => withRoot((root) => {
  const target = '123@chatroom'
  const rows = [[1, 1, DAY + 10], [2, 1, DAY + 20]]
  const exported = [{ id: `1:${DAY + 10}`, timestamp: DAY + 10, media: {} }]
  const { output } = makeExport(root, { target, rows, exported })
  const work = join(root, 'work')
  const bad = runWorkAudit({ output, workDir: work })
  assert.equal(bad.exitCode, 5)
  assert.equal(bad.report.schema, 'wechat-export-audit/v1')
  assert.equal(bad.report.success, false)
  assert.equal(bad.report.totals.targets, 1)
  assert.equal(bad.report.totals.completeTargets, 0)
  assert.equal(bad.report.totals.dbMessages, 2)
  assert.equal(bad.report.totals.rawMessages, 2)
  assert.equal(bad.report.totals.exportedMessages, 1)
  assert.match(bad.stdout, /完整性校验：0\/1 个会话通过/)
  assert.match(bad.stdout, /✗ 测试会话: 导出\+跳过 ≠ 原始/)
  const onDisk = JSON.parse(readFileSync(join(output, 'audit.json'), 'utf8'))
  assert.equal(onDisk.success, false)
  assert.equal(onDisk.generatedAt, bad.report.generatedAt)

  const asJson = runWorkAudit({ output, workDir: work, json: true })
  assert.equal(JSON.parse(asJson.stdout).totals.dbMessages, 2)

  const missingOutput = runWorkAudit({ output: join(root, 'nope'), workDir: work })
  assert.equal(missingOutput.exitCode, 1)
  assert.match(missingOutput.error, /不是有效的导出目录/)
}))
