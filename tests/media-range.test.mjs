import test from 'node:test'
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { copyFileSync, existsSync, readFileSync, writeFileSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { makeWorkspace } from './helpers.mjs'
import { exportAssets, isNativeWeflow } from '../scripts/lib/weflow.mjs'

const here = dirname(fileURLToPath(import.meta.url))
const repoRoot = dirname(here)
const mainScript = join(repoRoot, 'scripts', 'wechat-export.mjs')
const fakeWeFlow = join(repoRoot, 'tests', 'fixtures', 'fake-weflow.mjs')

test('native shim answers --version without spawning Python', () => {
  const shim = join(repoRoot, 'scripts', 'native-weflow.mjs')
  const res = spawnSync(process.execPath, [shim, '--version'], {
    encoding: 'utf8',
    windowsHide: true,
    timeout: 10_000,
    // A missing interpreter would make the spawn path fail loudly.
    env: { ...process.env, WEFLOW_NATIVE_PYTHON: join(repoRoot, 'no-such-python.exe') },
  })
  assert.equal(res.status, 0, res.stderr)
  assert.equal(res.stdout.trim(), 'native-4.2')
})

function run(ws, args, env = {}) {
  const res = spawnSync(process.execPath, [mainScript, ...args], {
    encoding: 'utf8',
    windowsHide: true,
    timeout: 120_000,
    env: { ...process.env, FAKE_WEFLOW_FIXTURE: ws.fixturePath, ...env },
  })
  let json = null
  try {
    json = JSON.parse(res.stdout)
  } catch {
    json = null
  }
  return { status: res.status, stdout: res.stdout, stderr: res.stderr, json }
}

function readLog(path) {
  if (!existsSync(path)) return []
  return readFileSync(path, 'utf8')
    .split(/\r?\n/)
    .filter(Boolean)
    .map((line) => JSON.parse(line))
}

function makeNativeCopy(ws) {
  const copy = join(ws.root, 'native-weflow.mjs')
  copyFileSync(fakeWeFlow, copy)
  return copy
}

// Adds a second image message on 2026-01-06 so the media days span two days.
function fixtureWithTwoMediaDays(ws) {
  const fixture = JSON.parse(readFileSync(ws.fixturePath, 'utf8'))
  const day = Math.floor(new Date(2026, 0, 6, 10, 0, 0).getTime() / 1000)
  fixture.messages['123@chatroom'].push({
    localId: 99, serverId: 's99', localType: 3, createTime: day,
    isSend: 0, senderUsername: 'wxid_lisi',
    content: '<msg><img md5="99999999999999999999999999999999"/></msg>',
    rawContent: '<msg><img md5="99999999999999999999999999999999"/></msg>',
    parsedContent: '[图片]', messageType: 'image',
  })
  const path = join(ws.root, 'fixture-two-days.json')
  writeFileSync(path, JSON.stringify(fixture), 'utf8')
  return path
}

test('isNativeWeflow only matches the bundled native shim', () => {
  assert.equal(isNativeWeflow({ display: 'C:\\repo\\scripts\\native-weflow.mjs' }), true)
  assert.equal(isNativeWeflow({ display: '/opt/skill/scripts/native-weflow.mjs' }), true)
  assert.equal(isNativeWeflow({ display: 'C:\\repo\\tests\\fixtures\\fake-weflow.mjs' }), false)
  assert.equal(isNativeWeflow({ display: 'C:\\npm\\weflow-cli\\cli.cjs' }), false)
  assert.equal(isNativeWeflow({ display: 'C:\\x\\native-weflow.mjs.bak' }), false)
  assert.equal(isNativeWeflow(null), false)
})

test('exportAssets forwards range and full-image flags', async () => {
  const ws = makeWorkspace()
  const log = join(ws.root, 'weflow.log')
  try {
    const ctx = {
      kind: 'node',
      command: process.execPath,
      prefix: [fakeWeFlow],
      display: fakeWeFlow,
    }
    const out = join(ws.root, 'assets')
    const previous = process.env.FAKE_WEFLOW_LOG
    const previousFixture = process.env.FAKE_WEFLOW_FIXTURE
    process.env.FAKE_WEFLOW_LOG = log
    process.env.FAKE_WEFLOW_FIXTURE = ws.fixturePath
    let res
    try {
      res = await exportAssets(ctx, {
        talker: '123@chatroom',
        outputDir: out,
        fromArg: '2026-01-05',
        toArg: '2026-01-06',
        limit: 0,
        fullImages: true,
        timeoutMs: 30_000,
      })
    } finally {
      if (previous === undefined) delete process.env.FAKE_WEFLOW_LOG
      else process.env.FAKE_WEFLOW_LOG = previous
      if (previousFixture === undefined) delete process.env.FAKE_WEFLOW_FIXTURE
      else process.env.FAKE_WEFLOW_FIXTURE = previousFixture
    }
    assert.equal(res.success, true)
    // Export only runs once, with range flags and no --date.
    const calls = readLog(log).filter((args) => args[0] === 'export')
    assert.equal(calls.length, 1)
    const args = calls[0]
    assert.deepEqual(args.slice(args.indexOf('--from'), args.indexOf('--from') + 4),
      ['--from', '2026-01-05', '--to', '2026-01-06'])
    assert.ok(args.includes('--full-images'))
    assert.equal(args.includes('--date'), false)
  } finally {
    ws.cleanup()
  }
})

test('legacy weflow keeps the per-day media loop', () => {
  const ws = makeWorkspace()
  const log = join(ws.root, 'weflow.log')
  try {
    const fixturePath = fixtureWithTwoMediaDays(ws)
    const res = run(ws, [
      '--weflow', fakeWeFlow,
      '--weflow-config', ws.configPath,
      '--video-root', ws.accountRoot,
      '--output', ws.outDir,
      '--json',
      '--target', '项目群',
      '--from', '2026-01-05', '--to', '2026-01-06',
      '--types', 'all',
    ], { FAKE_WEFLOW_FIXTURE: fixturePath, FAKE_WEFLOW_LOG: log })
    assert.equal(res.status, 0, res.stderr)
    assert.ok(res.json, res.stdout)
    const mediaCalls = readLog(log).filter((args) => args[0] === 'export' && args.includes('--media'))
    assert.equal(mediaCalls.length, 2)
    const dates = mediaCalls.map((args) => args[args.indexOf('--date') + 1])
    assert.deepEqual(dates, ['2026-01-05', '2026-01-06'])
    assert.ok(mediaCalls.every((args) => !args.includes('--from')))
    const bundleDir = join(ws.outDir, res.json.bundles[0].dir)
    const manifest = JSON.parse(readFileSync(join(bundleDir, 'manifest.json'), 'utf8'))
    assert.equal(manifest.source.mediaExtraction.strategyUsed, 'day')
    assert.equal(manifest.source.mediaExtraction.runs, 2)
    assert.equal(manifest.stats.media.images.found, 2)
    assert.equal(manifest.stats.media.files.found, 1)
  } finally {
    ws.cleanup()
  }
})

test('native shim extracts media in the same export call (single pass)', () => {
  const ws = makeWorkspace()
  const log = join(ws.root, 'weflow.log')
  try {
    const shim = makeNativeCopy(ws)
    const fixturePath = fixtureWithTwoMediaDays(ws)
    const res = run(ws, [
      '--weflow', shim,
      '--weflow-config', ws.configPath,
      '--video-root', ws.accountRoot,
      '--output', ws.outDir,
      '--json',
      '--target', '项目群',
      '--from', '2026-01-05', '--to', '2026-01-06',
      '--types', 'all',
    ], { FAKE_WEFLOW_FIXTURE: fixturePath, FAKE_WEFLOW_LOG: log })
    assert.equal(res.status, 0, res.stderr)
    assert.ok(res.json, res.stdout)
    // Exactly one export process: JSON + `--media` together, no second pass.
    const calls = readLog(log).filter((args) => args[0] === 'export')
    assert.equal(calls.length, 1)
    const args = calls[0]
    assert.ok(args.includes('--media'))
    assert.equal(args[args.indexOf('--from') + 1], '2026-01-05')
    assert.equal(args[args.indexOf('--to') + 1], '2026-01-06')
    assert.equal(args.includes('--date'), false)

    const bundleDir = join(ws.outDir, res.json.bundles[0].dir)
    const manifest = JSON.parse(readFileSync(join(bundleDir, 'manifest.json'), 'utf8'))
    assert.equal(manifest.source.mediaExtraction.strategyUsed, 'single-pass')
    assert.equal(manifest.source.mediaExtraction.runs, 1)
    assert.equal(manifest.source.mediaExtraction.completed, 1)
    assert.equal(manifest.stats.media.images.found, 2)
    assert.equal(manifest.stats.media.files.found, 1)
    assert.equal(existsSync(join(bundleDir, 'raw', '_asset-runs')), false)
  } finally {
    ws.cleanup()
  }
})

test('native shim with --full-images falls back to the separate range pass', () => {
  const ws = makeWorkspace()
  const log = join(ws.root, 'weflow.log')
  try {
    const shim = makeNativeCopy(ws)
    const fixturePath = fixtureWithTwoMediaDays(ws)
    const res = run(ws, [
      '--weflow', shim,
      '--weflow-config', ws.configPath,
      '--video-root', ws.accountRoot,
      '--output', ws.outDir,
      '--json',
      '--target', '项目群',
      '--from', '2026-01-05', '--to', '2026-01-06',
      '--types', 'all',
      '--full-images',
    ], { FAKE_WEFLOW_FIXTURE: fixturePath, FAKE_WEFLOW_LOG: log })
    assert.equal(res.status, 0, res.stderr)
    assert.ok(res.json, res.stdout)
    const calls = readLog(log).filter((args) => args[0] === 'export')
    assert.equal(calls.length, 2)
    const plain = calls.find((args) => !args.includes('--media'))
    const media = calls.find((args) => args.includes('--media'))
    assert.ok(plain && media)
    assert.ok(media.includes('--full-images'))
    assert.equal(media[media.indexOf('--from') + 1], '2026-01-05')
    assert.equal(media[media.indexOf('--to') + 1], '2026-01-06')

    const bundleDir = join(ws.outDir, res.json.bundles[0].dir)
    const manifest = JSON.parse(readFileSync(join(bundleDir, 'manifest.json'), 'utf8'))
    assert.equal(manifest.source.mediaExtraction.strategyUsed, 'range')
    assert.equal(manifest.stats.media.images.found, 2)
    assert.equal(manifest.stats.media.files.found, 1)
    assert.ok(existsSync(join(bundleDir, 'raw', '_asset-runs', 'range-2026-01-05_2026-01-06')))
  } finally {
    ws.cleanup()
  }
})

test('--media-strategy day still forces the per-day loop on the native shim', () => {
  const ws = makeWorkspace()
  const log = join(ws.root, 'weflow.log')
  try {
    const shim = makeNativeCopy(ws)
    const fixturePath = fixtureWithTwoMediaDays(ws)
    const res = run(ws, [
      '--weflow', shim,
      '--weflow-config', ws.configPath,
      '--video-root', ws.accountRoot,
      '--output', ws.outDir,
      '--json',
      '--target', '项目群',
      '--from', '2026-01-05', '--to', '2026-01-06',
      '--types', 'all',
      '--media-strategy', 'day',
    ], { FAKE_WEFLOW_FIXTURE: fixturePath, FAKE_WEFLOW_LOG: log })
    assert.equal(res.status, 0, res.stderr)
    const mediaCalls = readLog(log).filter((args) => args[0] === 'export' && args.includes('--media'))
    assert.equal(mediaCalls.length, 2)
    assert.ok(mediaCalls.every((args) => args.includes('--date')))
    assert.ok(mediaCalls.every((args) => !args.includes('--from')))
    const bundleDir = join(ws.outDir, res.json.bundles[0].dir)
    const manifest = JSON.parse(readFileSync(join(bundleDir, 'manifest.json'), 'utf8'))
    assert.equal(manifest.source.mediaExtraction.strategyUsed, 'day')
    assert.equal(manifest.source.mediaExtraction.runs, 2)
  } finally {
    ws.cleanup()
  }
})
