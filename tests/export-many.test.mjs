import test from 'node:test'
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { existsSync, mkdirSync, mkdtempSync, readdirSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { DatabaseSync } from 'node:sqlite'
import { exportMany } from '../scripts/lib/weflow.mjs'

const here = dirname(fileURLToPath(import.meta.url))
const repoRoot = dirname(here)
const mainScript = join(repoRoot, 'scripts', 'wechat-export.mjs')

const GROUP = '123@chatroom'
const PERSON = 'wxid_zhangsan'
const TS = Math.floor(new Date(2026, 0, 5, 10, 0, 0).getTime() / 1000)

function findPython() {
  for (const candidate of ['python', 'python3', 'py']) {
    const res = spawnSync(candidate, ['-c', 'print(1)'], { encoding: 'utf8', windowsHide: true })
    if (res.status !== 0) continue
    if (process.platform === 'win32') {
      const which = spawnSync('where', [candidate], { encoding: 'utf8', windowsHide: true })
      return which.status === 0 ? which.stdout.split(/\r?\n/)[0].trim() : ''
    }
    const which = spawnSync('which', [candidate], { encoding: 'utf8', windowsHide: true })
    return which.status === 0 ? which.stdout.split(/\r?\n/)[0].trim() : ''
  }
  return ''
}

// Stand-in for native-backend.py. Logs argv and implements just enough of
// `export` / `export-many` / `media` to exercise the batching code path.
// `export-many` is rejected when FAKE_NATIVE_NO_BATCH=1 (old backend).
const STAND_IN_BACKEND = String.raw`
import json, os, sys
args = sys.argv[1:]
log = os.environ.get("FAKE_NATIVE_LOG")
if log:
    with open(log, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(args) + "\n")

def opt(name, default=""):
    return args[args.index(name) + 1] if name in args else default

def messages_for(talker):
    return [{
        "localId": 1, "serverId": "s1", "localType": 1, "createTime": int(os.environ["FAKE_NATIVE_TS"]),
        "isSend": 0, "senderUsername": "wxid_lisi", "content": talker + " hello",
        "rawContent": talker + " hello", "parsedContent": talker + " hello",
        "messageType": "text",
    }]

def write_target(talker, output, media_flag):
    os.makedirs(output, exist_ok=True)
    path = os.path.join(output, talker + "_messages.json")
    rows = messages_for(talker)
    with open(path, "w", encoding="utf-8") as fh:
        json.dump({"schema": "weflow-message/v1", "source": "fake-native", "generatedAt": "",
                   "coverage": {"requestedLimit": 0, "returned": len(rows), "mayHaveMore": False,
                                "boundary": {"createTime": rows[-1]["createTime"], "localId": 1}},
                   "messages": rows}, fh, ensure_ascii=False, indent=2)
    media = None
    if media_flag:
        assets = os.path.join(output, talker + "_assets")
        os.makedirs(assets, exist_ok=True)
        with open(os.path.join(assets, "manifest.json"), "w", encoding="utf-8") as fh:
            json.dump({"schema": "weflow-media-manifest/v2", "messages": {},
                       "documents": {"written": 0, "copied": 0, "unavailable": 0}}, fh)
        media = {"assets": {"dir": talker + "_assets", "items": 0}}
    return {"success": True, "format": "json", "contract": "weflow-v1", "talker": talker,
            "path": path, "count": len(rows), "media": media}

command = args[0]
if command == "media":
    print(json.dumps({"success": True, "total": 0, "rows": []}))
    sys.exit(0)
if command == "export":
    talker = args[1]
    res = write_target(talker, opt("--output"), "--media" in args)
    res.pop("talker", None)
    print(json.dumps(res))
    sys.exit(0)
if command == "export-many":
    if os.environ.get("FAKE_NATIVE_NO_BATCH") == "1":
        print(json.dumps({"success": False, "code": "UNSUPPORTED_COMMAND", "error": "unsupported"}))
        sys.exit(1)
    talkers = []
    for item in args[1:]:
        if item.startswith("--"):
            break
        talkers.append(item)
    output = opt("--output")
    results = []
    for talker in talkers:
        if talker == "999@chatroom":
            results.append({"talker": talker, "success": False, "code": "NO_MESSAGES", "error": "未找到消息"})
            continue
        results.append(write_target(talker, output, "--media" in args))
    print(json.dumps({"success": True, "format": "json", "contract": "weflow-v1", "results": results},
                     ensure_ascii=False))
    sys.exit(0)
print(json.dumps({"success": False, "error": "unsupported command: " + command}))
sys.exit(1)
`

function makeNativeWorkspace({ noBatch = false } = {}) {
  const root = mkdtempSync(join(tmpdir(), 'wechat-export-many-'))
  const work = join(root, 'work')
  for (const sub of ['message', 'contact', 'session']) mkdirSync(join(work, sub), { recursive: true })
  const account = join(root, 'account')
  mkdirSync(join(account, 'msg', 'video'), { recursive: true })

  const contactDb = new DatabaseSync(join(work, 'contact', 'contact.db'))
  contactDb.exec('create table contact (username text, remark text, nick_name text)')
  contactDb.exec('create table my_user_info (user_name text, nick_name text)')
  const addContact = contactDb.prepare('insert into contact values (?, ?, ?)')
  addContact.run(GROUP, '项目群', '')
  addContact.run(PERSON, '张三', 'ZS')
  addContact.run('wxid_lisi', '李四', 'LS')
  addContact.run('wxid_me', '我', 'Me')
  addContact.run('999@chatroom', '空群', '')
  contactDb.prepare('insert into my_user_info values (?, ?)').run('wxid_me', 'Me')
  contactDb.close()

  const sessionDb = new DatabaseSync(join(work, 'session', 'session.db'))
  sessionDb.exec('create table SessionTable (username text, last_timestamp integer, summary text)')
  const addSession = sessionDb.prepare('insert into SessionTable values (?, ?, ?)')
  addSession.run(GROUP, TS + 60, 'hello')
  addSession.run(PERSON, TS + 10, 'hi')
  addSession.run('999@chatroom', TS, '')
  sessionDb.close()

  // Shim file only needs to exist and be named native-weflow.mjs; the
  // direct-spawn path (native-weflow.mjs + native-backend.py beside it) is
  // what runs, so the shim body is never executed.
  const scripts = join(root, 'scripts')
  mkdirSync(scripts, { recursive: true })
  const shim = join(scripts, 'native-weflow.mjs')
  writeFileSync(shim, '#!/usr/bin/env node\n', 'utf8')
  writeFileSync(join(scripts, 'native-backend.py'), STAND_IN_BACKEND, 'utf8')

  // Fake venv layout for the in-process readiness check (site-packages
  // presence mirrors `check`); actual spawns use WEFLOW_NATIVE_PYTHON.
  const venv = join(root, 'venv')
  const venvScripts = process.platform === 'win32' ? join(venv, 'Scripts') : join(venv, 'bin')
  mkdirSync(venvScripts, { recursive: true })
  const venvPython = join(venvScripts, process.platform === 'win32' ? 'python.exe' : 'python')
  writeFileSync(venvPython, '', 'utf8')
  writeFileSync(join(venv, 'pyvenv.cfg'), 'home = C:\\Python312\nversion = 3.12.10\n', 'utf8')
  for (const dep of ['zstandard', 'cryptography']) {
    mkdirSync(join(venv, 'Lib', 'site-packages', dep), { recursive: true })
  }

  const configPath = join(root, 'config.json')
  writeFileSync(configPath, JSON.stringify({
    wxid: 'wxid_me',
    workDir: work,
    accountRoot: account,
    venvPython,
  }), 'utf8')
  const log = join(root, 'native.log')

  return {
    root,
    work,
    account,
    shim,
    configPath,
    log,
    outDir: join(root, 'out'),
    cleanup: () => rmSync(root, { recursive: true, force: true }),
    noBatch,
  }
}

function runMain(ws, args) {
  const env = {
    ...process.env,
    WEFLOW_NATIVE_PYTHON: findPython(),
    WEFLOW_NATIVE_CONFIG: ws.configPath,
    WEFLOW_NATIVE_WORK: ws.work,
    WEFLOW_NATIVE_ACCOUNT: ws.account,
    FAKE_NATIVE_LOG: ws.log,
    FAKE_NATIVE_TS: String(TS),
  }
  delete env.WEFLOW_NATIVE_REFRESH_VIDEO_INDEX
  if (ws.noBatch) env.FAKE_NATIVE_NO_BATCH = '1'
  else delete env.FAKE_NATIVE_NO_BATCH
  const res = spawnSync(process.execPath, [mainScript, ...args], {
    encoding: 'utf8',
    windowsHide: true,
    timeout: 120_000,
    env,
  })
  let json = null
  try {
    json = JSON.parse(res.stdout)
  } catch {
    json = null
  }
  return { status: res.status, stdout: res.stdout, stderr: res.stderr, json }
}

function readLog(ws) {
  if (!existsSync(ws.log)) return []
  return readFileSync(ws.log, 'utf8').split(/\r?\n/).filter(Boolean).map((line) => JSON.parse(line))
}

function baseArgs(ws, targets, extra = []) {
  return [
    '--weflow', ws.shim,
    '--weflow-config', ws.configPath,
    '--output', ws.outDir,
    '--json',
    '--from', '2026-01-05', '--to', '2026-01-06',
    ...targets.flatMap((target) => ['--target', target]),
    ...extra,
  ]
}

test('exportMany is not offered to external weflow-cli contexts', () => {
  const ctx = { kind: 'node', command: process.execPath, prefix: ['C://npm//weflow-cli//cli.cjs'], display: 'C://npm//weflow-cli//cli.cjs' }
  assert.equal(exportMany(ctx, { talkers: [GROUP], outputDir: '/tmp/x' }), null)
  assert.deepEqual(exportMany({ display: 'C:\\repo\\scripts\\native-weflow.mjs' }, { talkers: [] }), { success: true, results: [] })
})

test('multiple targets export in one native backend process', () => {
  const ws = makeNativeWorkspace()
  try {
    const res = runMain(ws, baseArgs(ws, ['项目群', '张三'], ['--types', 'text']))
    assert.equal(res.status, 0, res.stderr)
    assert.ok(res.json, res.stdout)
    assert.equal(res.json.success, true)
    assert.equal(res.json.totals.targets, 2)

    const calls = readLog(ws)
    const batch = calls.filter((args) => args[0] === 'export-many')
    assert.equal(batch.length, 1, JSON.stringify(calls))
    assert.equal(calls.filter((args) => args[0] === 'export').length, 0, 'no per-target export process')
    const batchArgs = batch[0]
    assert.ok(batchArgs.includes(GROUP) && batchArgs.includes(PERSON))
    assert.equal(batchArgs[batchArgs.indexOf('--from') + 1], '2026-01-05')
    assert.equal(batchArgs[batchArgs.indexOf('--to') + 1], '2026-01-06')
    assert.ok(batchArgs.includes('--output'))
    assert.equal(batchArgs.includes('--media'), false)

    // Each bundle got its own raw JSON moved out of the shared staging dir.
    assert.equal(res.json.bundles.length, 2)
    const byId = new Map(res.json.bundles.map((entry) => [entry.target.id, entry]))
    for (const [id, text] of [[GROUP, '123@chatroom hello'], [PERSON, 'wxid_zhangsan hello']]) {
      const dir = join(ws.outDir, byId.get(id).dir)
      const raw = JSON.parse(readFileSync(join(dir, 'raw', `${id}_messages.json`), 'utf8'))
      assert.equal(raw.source, 'fake-native')
      assert.equal(raw.messages[0].rawContent, text)
    }
    // Staging directory is cleaned up.
    assert.deepEqual(readdirSync(ws.outDir).filter((name) => name.startsWith('.export-many-')), [])
  } finally {
    ws.cleanup()
  }
})

test('single-target export does not use export-many', () => {
  const ws = makeNativeWorkspace()
  try {
    const res = runMain(ws, baseArgs(ws, ['项目群'], ['--types', 'text']))
    assert.equal(res.status, 0, res.stderr)
    const calls = readLog(ws).filter((args) => args[0] === 'export' || args[0] === 'export-many')
    assert.deepEqual(calls.map((args) => args[0]), ['export'])
    assert.equal(calls[0].includes('--media'), false)
  } finally {
    ws.cleanup()
  }
})

test('batch falls back to per-target export for an older backend', () => {
  const ws = makeNativeWorkspace({ noBatch: true })
  try {
    const res = runMain(ws, baseArgs(ws, ['项目群', '张三'], ['--types', 'text']))
    assert.equal(res.status, 0, res.stderr)
    assert.ok(res.json, res.stdout)
    assert.equal(res.json.totals.targets, 2)
    const calls = readLog(ws).filter((args) => args[0] === 'export' || args[0] === 'export-many')
    assert.equal(calls.filter((args) => args[0] === 'export-many').length, 1)
    assert.equal(calls.filter((args) => args[0] === 'export').length, 2)
    const byId = new Map(res.json.bundles.map((entry) => [entry.target.id, entry]))
    const raw = JSON.parse(readFileSync(join(ws.outDir, byId.get(GROUP).dir, 'raw', `${GROUP}_messages.json`), 'utf8'))
    assert.equal(raw.messages[0].rawContent, '123@chatroom hello')
  } finally {
    ws.cleanup()
  }
})

test('batch passes --media and keeps single-pass media metadata', () => {
  const ws = makeNativeWorkspace()
  try {
    const res = runMain(ws, baseArgs(ws, ['项目群', '张三'], ['--types', 'text,image']))
    assert.equal(res.status, 0, res.stderr)
    assert.ok(res.json, res.stdout)
    const calls = readLog(ws)
    const batch = calls.filter((args) => args[0] === 'export-many')
    assert.equal(batch.length, 1, JSON.stringify(calls))
    assert.ok(batch[0].includes('--media'))
    assert.equal(calls.filter((args) => args[0] === 'export').length, 0)
    for (const bundle of res.json.bundles) {
      const manifest = JSON.parse(readFileSync(join(ws.outDir, bundle.dir, 'manifest.json'), 'utf8'))
      assert.equal(manifest.source.mediaExtraction.strategyUsed, 'single-pass')
      assert.equal(manifest.source.mediaExtraction.runs, 1)
    }
    // Assets written by the backend were moved into each bundle's raw dir.
    const groupBundle = res.json.bundles.find((entry) => entry.target.id === GROUP)
    assert.ok(existsSync(join(ws.outDir, groupBundle.dir, 'raw', `${GROUP}_assets`, 'manifest.json')))
  } finally {
    ws.cleanup()
  }
})

test('a talker with no messages in a batch becomes a warning and the others succeed', () => {
  const ws = makeNativeWorkspace()
  try {
    const res = runMain(ws, baseArgs(ws, ['项目群', '空群', '张三'], ['--types', 'text']))
    assert.equal(res.status, 0, res.stderr)
    assert.ok(res.json, res.stdout)
    assert.equal(res.json.success, true)
    // The empty talker still gets a (0-message) bundle, like the sequential path.
    assert.equal(res.json.totals.targets, 3)
    assert.equal(res.json.bundles.length, 3)
    const empty = res.json.bundles.find((entry) => entry.target.id === '999@chatroom')
    assert.equal(empty.stats.exportedMessages, 0)
    assert.ok(res.json.warnings.some((line) => line.includes('空群') && line.includes('该时间范围内没有消息')))
    assert.deepEqual(readdirSync(ws.outDir).filter((name) => name.startsWith('.export-many-')), [])
  } finally {
    ws.cleanup()
  }
})
