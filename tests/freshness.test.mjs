import test from 'node:test'
import assert from 'node:assert/strict'
import { mkdtemp, mkdir, rm, utimes, writeFile } from 'node:fs/promises'
import { join } from 'node:path'
import { tmpdir } from 'node:os'
import {
  readStamp,
  sourceFingerprint,
  sourceFingerprintSync,
  workIsFresh,
  workIsFreshSync,
  writeStamp,
} from '../scripts/lib/freshness.mjs'

async function setup() {
  const root = await mkdtemp(join(tmpdir(), 'wechat-freshness-'))
  const account = join(root, 'account')
  const base = join(root, 'base')
  const work = join(base, 'work')
  await mkdir(join(account, 'db_storage', 'message'), { recursive: true })
  await mkdir(work, { recursive: true })
  await writeFile(join(account, 'db_storage', 'message', 'message_0.db'), 'db')
  await writeFile(join(account, 'db_storage', 'message', 'message_0.db-wal'), 'wal')
  await writeFile(join(base, 'keys.json'), '{}')
  const config = { baseDir: base, workDir: work, accountRoot: account }
  const fingerprint = await sourceFingerprint(account, join(base, 'keys.json'))
  await writeStamp(base, { accountRoot: account, workDir: work, fingerprint })
  return { root, account, base, work, config }
}

test('source fingerprint matches between async and sync variants', async () => {
  const root = await mkdtemp(join(tmpdir(), 'wechat-freshness-'))
  try {
    const account = join(root, 'account')
    const base = join(root, 'base')
    await mkdir(join(account, 'db_storage', 'session'), { recursive: true })
    await mkdir(base, { recursive: true })
    await writeFile(join(account, 'db_storage', 'session', 'session.db'), 's')
    await writeFile(join(base, 'keys.json'), '{}')
    assert.equal(
      await sourceFingerprint(account, join(base, 'keys.json')),
      sourceFingerprintSync(account, join(base, 'keys.json')),
    )
  } finally {
    await rm(root, { recursive: true, force: true })
  }
})

test('wal and shm churn alone does not mark work stale', async () => {
  const { root, account, base, config } = await setup()
  try {
    assert.equal(await workIsFresh(config), true)
    assert.equal(workIsFreshSync(config), true)

    // WeChat rewrites the 4 MB WAL/SHM files while running; decrypt only reads
    // the main .db files, so these must not trigger a rebuild.
    await writeFile(join(account, 'db_storage', 'message', 'message_0.db-wal'), 'wal-changed-bytes')
    await writeFile(join(account, 'db_storage', 'message', 'message_0.db-shm'), 'shm')
    const future = new Date(Date.now() + 60_000)
    await utimes(join(account, 'db_storage', 'message', 'message_0.db-wal'), future, future)
    assert.equal(await workIsFresh(config), true)
    assert.equal(workIsFreshSync(config), true)
    assert.ok(await readStamp(base))
  } finally {
    await rm(root, { recursive: true, force: true })
  }
})

test('main db change or keys change marks work stale', async () => {
  const { root, account, base, config } = await setup()
  try {
    // Size change of the main .db (WAL checkpoint writing pages).
    await writeFile(join(account, 'db_storage', 'message', 'message_0.db'), 'db-grown')
    assert.equal(await workIsFresh(config), false)
    assert.equal(workIsFreshSync(config), false)

    // Restamp, then touch the main .db mtime only. While WeChat runs it
    // checkpoints the WAL into the main .db every minute or two (same size,
    // new mtime); within the grace window this must not force a rebuild.
    await writeStamp(base, {
      accountRoot: account,
      workDir: config.workDir,
      fingerprint: await sourceFingerprint(account, join(base, 'keys.json')),
    })
    assert.equal(workIsFreshSync(config), true)
    const future = new Date(Date.now() + 60_000)
    await utimes(join(account, 'db_storage', 'message', 'message_0.db'), future, future)
    assert.equal(await workIsFresh(config), true)
    assert.equal(workIsFreshSync(config), true)

    // With the grace window disabled the mtime-only change is stale again.
    process.env.WECHAT_EXPORT_REFRESH_TTL_SECONDS = '0'
    try {
      assert.equal(await workIsFresh(config), false)
      assert.equal(workIsFreshSync(config), false)
    } finally {
      delete process.env.WECHAT_EXPORT_REFRESH_TTL_SECONDS
    }

    // Restamp, then change the key cache: never tolerated.
    await writeStamp(base, {
      accountRoot: account,
      workDir: config.workDir,
      fingerprint: await sourceFingerprint(account, join(base, 'keys.json')),
    })
    assert.equal(workIsFreshSync(config), true)
    await writeFile(join(base, 'keys.json'), '{"keys":1}')
    assert.equal(await workIsFresh(config), false)
  } finally {
    await rm(root, { recursive: true, force: true })
  }
})

test('mtime-only tolerance expires after the refresh TTL', async () => {
  const { root, account, base, config } = await setup()
  try {
    await writeStamp(base, {
      accountRoot: account,
      workDir: config.workDir,
      fingerprint: await sourceFingerprint(account, join(base, 'keys.json')),
    })
    const future = new Date(Date.now() + 60_000)
    await utimes(join(account, 'db_storage', 'message', 'message_0.db'), future, future)
    assert.equal(workIsFreshSync(config), true)

    // A 1-second TTL: once the stamp is older than that, the same mtime-only
    // difference is treated as a real change and triggers one rebuild.
    process.env.WECHAT_EXPORT_REFRESH_TTL_SECONDS = '1'
    try {
      assert.equal(workIsFreshSync(config), true)
      await new Promise((resolve) => setTimeout(resolve, 1100))
      assert.equal(workIsFreshSync(config), false)
    } finally {
      delete process.env.WECHAT_EXPORT_REFRESH_TTL_SECONDS
    }
  } finally {
    await rm(root, { recursive: true, force: true })
  }
})
