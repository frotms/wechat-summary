import test from 'node:test'
import assert from 'node:assert/strict'
import { spawnSync } from 'node:child_process'
import { copyFileSync, existsSync, mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'
import { DatabaseSync } from 'node:sqlite'
import { localNativeInfo } from '../scripts/lib/native-info.mjs'
import { getNativeInfo, nativeBackendTarget, runWeFlow } from '../scripts/lib/weflow.mjs'
import { makeWorkspace } from './helpers.mjs'

const here = dirname(fileURLToPath(import.meta.url))
const repoRoot = dirname(here)
const mainScript = join(repoRoot, 'scripts', 'wechat-export.mjs')
const fakeWeFlow = join(repoRoot, 'tests', 'fixtures', 'fake-weflow.mjs')

function makeWork() {
  const root = mkdtempSync(join(tmpdir(), 'wechat-native-info-'))
  const work = join(root, 'work')
  mkdirSync(join(work, 'message'), { recursive: true })
  mkdirSync(join(work, 'contact'), { recursive: true })
  mkdirSync(join(work, 'session'), { recursive: true })

  const contactDb = new DatabaseSync(join(work, 'contact', 'contact.db'))
  contactDb.exec('create table contact (username text, remark text, nick_name text)')
  const insertContact = contactDb.prepare('insert into contact values (?, ?, ?)')
  insertContact.run('123@chatroom', '项目群', '群昵称')
  insertContact.run('wxid_zhangsan', '张三', 'ZS')
  insertContact.run('wxid_lisi', '', '李四')
  insertContact.run('wx_help@openim', '客服', '客服')
  contactDb.close()

  const sessionDb = new DatabaseSync(join(work, 'session', 'session.db'))
  sessionDb.exec('create table SessionTable (username text, last_timestamp integer, summary text)')
  const insertSession = sessionDb.prepare('insert into SessionTable values (?, ?, ?)')
  insertSession.run('123@chatroom', 1767664800, '收到')
  insertSession.run('wx_help@openim', 1767664900, 'openim 会话')
  insertSession.run('wxid_zhangsan', 1767578400, '你好')
  insertSession.run('wxid_unknown', 1767570000, '')
  sessionDb.close()

  return {
    root,
    work,
    cleanup: () => rmSync(root, { recursive: true, force: true }),
  }
}

/** Fake venv layout: <root>/Scripts/python.exe + Lib/site-packages + pyvenv.cfg. */
function makeVenv(root, { deps = ['zstandard', 'cryptography'] } = {}) {
  const venv = join(root, 'venv')
  const scripts = process.platform === 'win32' ? join(venv, 'Scripts') : join(venv, 'bin')
  mkdirSync(scripts, { recursive: true })
  const python = join(scripts, process.platform === 'win32' ? 'python.exe' : 'python')
  writeFileSync(python, '', 'utf8')
  writeFileSync(join(venv, 'pyvenv.cfg'), 'home = C:\\Python312\nversion = 3.12.10\n', 'utf8')
  mkdirSync(join(venv, 'Lib', 'site-packages'), { recursive: true })
  for (const dep of deps) mkdirSync(join(venv, 'Lib', 'site-packages', dep), { recursive: true })
  return python
}

test('localNativeInfo returns null without a usable work dir', () => {
  const keys = ['WEFLOW_NATIVE_WORK', 'WEFLOW_NATIVE_ACCOUNT', 'WEFLOW_NATIVE_PYTHON', 'WEFLOW_NATIVE_CONFIG']
  const previous = Object.fromEntries(keys.map((key) => [key, process.env[key]]))
  try {
    for (const key of keys) delete process.env[key]
    // Point the config fallback at a file that does not exist so a developer
    // machine's ~/.wechat-export/wechat42.json cannot satisfy the lookup.
    process.env.WEFLOW_NATIVE_CONFIG = join(tmpdir(), 'wechat-native-info-no-config.json')
    assert.equal(localNativeInfo({ workDir: '' }), null)
    assert.equal(localNativeInfo({ workDir: join(tmpdir(), 'wechat-native-info-missing-dir') }), null)
  } finally {
    for (const key of keys) {
      if (previous[key] === undefined) delete process.env[key]
      else process.env[key] = previous[key]
    }
  }
})

test('localNativeInfo mirrors native-backend.py info sessions/contacts', () => {
  const ws = makeWork()
  try {
    const payload = localNativeInfo({
      workDir: ws.work,
      accountRoot: join(ws.root, 'account'),
      venvPython: makeVenv(ws.root),
      sessionsLimit: 1000,
      contactsLimit: 5000,
      withContacts: true,
    })
    assert.equal(payload.success, true)
    assert.equal(payload.version, 'native-4.2')
    assert.equal(payload.check.schema, 'weflow-check/v1')
    assert.equal(payload.check.configuration.initialized, true)
    assert.equal(payload.check.configuration.messageDatabase, true)
    assert.equal(payload.check.wechatClient.running, true)
    assert.equal(payload.check.wechatClient.version, '4.2 (native)')
    assert.deepEqual(payload.check.wechatClient.dataDirs, [join(ws.root, 'account')])
    assert.deepEqual(payload.check.runtime.python, { available: true, version: '3.12.10' })
    assert.deepEqual(payload.check.dependencies, {
      required: { zstandard: true, cryptography: true },
      optional: {},
    })

    // Newest first, @openim skipped, displayName = remark || nick_name || username.
    assert.deepEqual(payload.sessions.map((item) => item.username), [
      '123@chatroom', 'wxid_zhangsan', 'wxid_unknown',
    ])
    assert.equal(payload.sessions[0].displayName, '项目群')
    assert.equal(payload.sessions[1].displayName, '张三')
    assert.equal(payload.sessions[2].displayName, 'wxid_unknown')
    assert.deepEqual(payload.sessions[0], {
      username: '123@chatroom',
      displayName: '项目群',
      remark: '',
      nickname: '项目群',
      lastTimestamp: 1767664800,
      unreadCount: 0,
      summary: '收到',
    })
    assert.equal(payload.sessions[2].summary, '')
    assert.equal(payload.contacts.length, 4)
    assert.deepEqual(payload.contacts[0], {
      username: '123@chatroom',
      displayName: '项目群',
      remark: '项目群',
      nickname: '群昵称',
      alias: '',
    })
    assert.equal(payload.contacts[2].displayName, '李四')
  } finally {
    ws.cleanup()
  }
})

test('localNativeInfo honours limits and omits contacts unless requested', () => {
  const ws = makeWork()
  try {
    const venv = makeVenv(ws.root)
    const limited = localNativeInfo({
      workDir: ws.work,
      venvPython: venv,
      sessionsLimit: 2,
      contactsLimit: 2,
      withContacts: true,
    })
    assert.deepEqual(limited.sessions.map((item) => item.username), ['123@chatroom', 'wxid_zhangsan'])
    assert.equal(limited.contacts.length, 2)

    const noContacts = localNativeInfo({ workDir: ws.work, venvPython: venv, sessionsLimit: 1 })
    assert.equal('contacts' in noContacts, false)
    assert.equal(noContacts.sessions.length, 1)

    // `--check` only needs the environment payload.
    const checkOnly = localNativeInfo({ workDir: ws.work, venvPython: venv, sessionsLimit: 0 })
    assert.deepEqual(checkOnly.sessions, [])
    assert.equal('contacts' in checkOnly, false)
  } finally {
    ws.cleanup()
  }
})

test('localNativeInfo reports missing python or dependencies like check_payload', () => {
  const ws = makeWork()
  try {
    const missing = localNativeInfo({
      workDir: ws.work,
      venvPython: join(ws.root, 'no-such-python.exe'),
      sessionsLimit: 1,
    })
    assert.equal(missing.check.runtime.python.available, false)
    assert.equal(missing.check.runtime.python.version, '')
    assert.deepEqual(missing.check.dependencies.required, {})

    const partial = localNativeInfo({
      workDir: ws.work,
      venvPython: makeVenv(ws.root, { deps: ['zstandard'] }),
      sessionsLimit: 1,
    })
    assert.deepEqual(partial.check.dependencies.required, { zstandard: true, cryptography: false })
  } finally {
    ws.cleanup()
  }
})

test('localNativeInfo tolerates missing session or contact databases', () => {
  const root = mkdtempSync(join(tmpdir(), 'wechat-native-info-empty-'))
  try {
    const work = join(root, 'work')
    mkdirSync(join(work, 'message'), { recursive: true })
    const payload = localNativeInfo({
      workDir: work,
      venvPython: join(root, 'no-such-python.exe'),
      sessionsLimit: 10,
      withContacts: true,
    })
    assert.equal(payload.success, true)
    assert.deepEqual(payload.sessions, [])
    assert.deepEqual(payload.contacts, [])
  } finally {
    rmSync(root, { recursive: true, force: true })
  }
})

test('localNativeInfo falls back to WEFLOW_NATIVE_CONFIG for work dir', () => {
  const ws = makeWork()
  const previous = process.env.WEFLOW_NATIVE_CONFIG
  const previousWork = process.env.WEFLOW_NATIVE_WORK
  try {
    delete process.env.WEFLOW_NATIVE_WORK
    const configPath = join(ws.root, 'wechat42.json')
    writeFileSync(configPath, JSON.stringify({ workDir: ws.work, accountRoot: join(ws.root, 'acc') }), 'utf8')
    process.env.WEFLOW_NATIVE_CONFIG = configPath
    const payload = localNativeInfo({ sessionsLimit: 1, venvPython: join(ws.root, 'none') })
    assert.equal(payload.sessions.length, 1)
  } finally {
    if (previous === undefined) delete process.env.WEFLOW_NATIVE_CONFIG
    else process.env.WEFLOW_NATIVE_CONFIG = previous
    if (previousWork !== undefined) process.env.WEFLOW_NATIVE_WORK = previousWork
    ws.cleanup()
  }
})

test('getNativeInfo answers in-process when native-backend.py sits beside the shim', () => {
  const ws = makeWork()
  const log = join(ws.root, 'weflow.log')
  try {
    // A copy of the fake shim named native-weflow.mjs logs every spawn; the
    // JS fast path must answer without ever starting it.
    const shimDir = join(ws.root, 'scripts')
    mkdirSync(shimDir, { recursive: true })
    const shim = join(shimDir, 'native-weflow.mjs')
    copyFileSync(fakeWeFlow, shim)
    writeFileSync(join(shimDir, 'native-backend.py'), '# placeholder\n', 'utf8')
    const ctx = { kind: 'node', command: process.execPath, prefix: [shim], display: shim }
    const previousLog = process.env.FAKE_WEFLOW_LOG
    const previousFixture = process.env.FAKE_WEFLOW_FIXTURE
    process.env.FAKE_WEFLOW_LOG = log
    process.env.FAKE_WEFLOW_FIXTURE = join(ws.root, 'unused-fixture.json')
    let data
    try {
      data = getNativeInfo(ctx, {
        sessionsLimit: 10,
        withContacts: true,
        workDir: ws.work,
        accountRoot: join(ws.root, 'account'),
        venvPython: join(ws.root, 'no-such-python.exe'),
      })
    } finally {
      if (previousLog === undefined) delete process.env.FAKE_WEFLOW_LOG
      else process.env.FAKE_WEFLOW_LOG = previousLog
      if (previousFixture === undefined) delete process.env.FAKE_WEFLOW_FIXTURE
      else process.env.FAKE_WEFLOW_FIXTURE = previousFixture
    }
    assert.ok(data, 'expected the in-process payload')
    assert.equal(data.version, 'native-4.2')
    assert.equal(data.sessions[0].username, '123@chatroom')
    assert.equal(data.contacts.length, 4)
    assert.equal(existsSync(log), false, 'the shim script should not have been spawned')

    // Without native-backend.py beside the shim (e.g. the test copy) the
    // Python-backed shim path is still used.
    const copyDir = join(ws.root, 'copy')
    mkdirSync(copyDir, { recursive: true })
    const copyShim = join(copyDir, 'native-weflow.mjs')
    copyFileSync(fakeWeFlow, copyShim)
    assert.equal(localNativeInfo({ workDir: ws.work, sessionsLimit: 1 })?.sessions.length, 1)
    const fallbackCtx = { kind: 'node', command: process.execPath, prefix: [copyShim], display: copyShim }
    const previousLog2 = process.env.FAKE_WEFLOW_LOG
    process.env.FAKE_WEFLOW_LOG = log
    process.env.FAKE_WEFLOW_FIXTURE = join(ws.root, 'fixture.json')
    writeFileSync(join(ws.root, 'fixture.json'), JSON.stringify({ sessions: [], contacts: [] }), 'utf8')
    let fallback
    try {
      fallback = getNativeInfo(fallbackCtx, { sessionsLimit: 10, workDir: ws.work })
    } finally {
      if (previousLog2 === undefined) delete process.env.FAKE_WEFLOW_LOG
      else process.env.FAKE_WEFLOW_LOG = previousLog2
    }
    // The fake shim has no `info` command, so the fallback spawn returns null.
    assert.equal(fallback, null)
    assert.ok(existsSync(log), 'fallback should spawn the shim')
    assert.equal(readFileSync(log, 'utf8').includes('"info"'), true)
  } finally {
    ws.cleanup()
  }
})

function runCli(args, env) {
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

/** Environment without inherited WEFLOW_NATIVE_* so the config file is the only source. */
function cleanEnv(extra = {}) {
  const env = { ...process.env, ...extra }
  for (const key of Object.keys(env)) {
    if (key.startsWith('WEFLOW_NATIVE_')) delete env[key]
  }
  return env
}

test('--check and --list read the native work databases without spawning Python', () => {
  const ws = makeWorkspace()
  const workWs = makeWork()
  try {
    const shim = join(ws.root, 'native-weflow.mjs')
    copyFileSync(fakeWeFlow, shim)
    writeFileSync(join(ws.root, 'native-backend.py'), '# placeholder\n', 'utf8')
    const log = join(ws.root, 'weflow.log')
    const venv = makeVenv(workWs.root)
    const configPath = join(ws.root, 'config.json')
    writeFileSync(configPath, JSON.stringify({
      ntDbPath: join(ws.accountRoot, 'db_storage', 'message', 'message_0.db'),
      wxid: 'wxid_me',
      workDir: workWs.work,
      accountRoot: ws.accountRoot,
      venvPython: venv,
    }), 'utf8')

    const check = runCli([
      '--weflow', shim,
      '--weflow-config', configPath,
      '--check', '--json',
    ], cleanEnv({ FAKE_WEFLOW_FIXTURE: ws.fixturePath, FAKE_WEFLOW_LOG: log }))
    assert.equal(check.status, 0, check.stderr)
    assert.ok(check.json, check.stdout)
    assert.equal(check.json.ready, true)
    assert.equal(check.json.mediaReady, true)
    assert.equal(check.json.weflow.version, 'native-4.2')
    assert.equal(check.json.check.python.available, true)
    assert.equal(check.json.check.python.version, '3.12.10')
    assert.deepEqual(check.json.check.missingRequiredDependencies, [])
    assert.equal(existsSync(log), false, 'no weflow-cli process should be spawned for --check')

    const list = runCli([
      '--weflow', shim,
      '--weflow-config', configPath,
      '--video-root', ws.accountRoot,
      '--list', '--json',
    ], cleanEnv({ FAKE_WEFLOW_FIXTURE: ws.fixturePath, FAKE_WEFLOW_LOG: log }))
    assert.equal(list.status, 0, list.stderr)
    assert.ok(list.json, list.stdout)
    // fake-weflow's sessions fixture has 4 entries; the work DB has 3 usable
    // sessions (the @openim row is skipped, wxid_unknown kept as fallback).
    assert.equal(list.json.count, 3)
    const names = list.json.sessions.map((item) => item.name).sort()
    assert.deepEqual(names, ['张三', 'wxid_unknown', '项目群'].sort())
    assert.equal(existsSync(log), false, '--list should be answered in-process')
  } finally {
    workWs.cleanup()
    ws.cleanup()
  }
})

test('nativeBackendTarget answers --version in JS and targets native-backend.py directly', () => {
  const ws = makeWork()
  const prevPython = process.env.WEFLOW_NATIVE_PYTHON
  const prevConfig = process.env.WEFLOW_NATIVE_CONFIG
  const prevWork = process.env.WEFLOW_NATIVE_WORK
  try {
    const shimDir = join(ws.root, 'scripts')
    mkdirSync(shimDir, { recursive: true })
    const shim = join(shimDir, 'native-weflow.mjs')
    copyFileSync(fakeWeFlow, shim)
    const backend = join(shimDir, 'native-backend.py')
    writeFileSync(backend, '# placeholder\n', 'utf8')
    const ctx = { kind: 'node', command: process.execPath, prefix: [shim], display: shim }
    const python = makeVenv(ws.root)

    // --version is a constant; no interpreter lookup needed.
    delete process.env.WEFLOW_NATIVE_PYTHON
    delete process.env.WEFLOW_NATIVE_CONFIG
    delete process.env.WEFLOW_NATIVE_WORK
    const version = nativeBackendTarget(ctx, ['--version'])
    assert.deepEqual(version, { version: 'native-4.2' })
    assert.equal(nativeBackendTarget(ctx, ['-v']).version, 'native-4.2')

    process.env.WEFLOW_NATIVE_PYTHON = python
    const target = nativeBackendTarget(ctx, ['export', '123@chatroom', 'json'])
    assert.equal(target.command, python)
    assert.deepEqual(target.prefix, [backend])
    assert.equal(target.env.PYTHONPATH, undefined)
    assert.equal(target.env.PYTHONIOENCODING, 'utf-8')

    // A missing interpreter keeps the shim path (the shim reports it clearly).
    process.env.WEFLOW_NATIVE_PYTHON = join(ws.root, 'no-such-python.exe')
    assert.equal(nativeBackendTarget(ctx, ['export', '123@chatroom', 'json']), null)

    // Without native-backend.py beside the shim the generic path is kept.
    const copyDir = join(ws.root, 'copy')
    mkdirSync(copyDir, { recursive: true })
    const copyShim = join(copyDir, 'native-weflow.mjs')
    copyFileSync(fakeWeFlow, copyShim)
    const copyCtx = { kind: 'node', command: process.execPath, prefix: [copyShim], display: copyShim }
    assert.equal(nativeBackendTarget(copyCtx, ['export', 'x', 'json']), null)
    // External weflow-cli (cli.cjs) never takes the native path.
    const cliCtx = { kind: 'node', command: process.execPath, prefix: ['C://npm//weflow-cli//cli.cjs'], display: 'C://npm//weflow-cli//cli.cjs' }
    assert.equal(nativeBackendTarget(cliCtx, ['export', 'x', 'json']), null)
  } finally {
    if (prevPython === undefined) delete process.env.WEFLOW_NATIVE_PYTHON
    else process.env.WEFLOW_NATIVE_PYTHON = prevPython
    if (prevConfig === undefined) delete process.env.WEFLOW_NATIVE_CONFIG
    else process.env.WEFLOW_NATIVE_CONFIG = prevConfig
    if (prevWork === undefined) delete process.env.WEFLOW_NATIVE_WORK
    else process.env.WEFLOW_NATIVE_WORK = prevWork
    ws.cleanup()
  }
})

test('runWeFlow direct-spawns native-backend.py and keeps error handling', () => {
  const ws = makeWork()
  const prevPython = process.env.WEFLOW_NATIVE_PYTHON
  try {
    const shimDir = join(ws.root, 'scripts')
    mkdirSync(shimDir, { recursive: true })
    const shim = join(shimDir, 'native-weflow.mjs')
    copyFileSync(fakeWeFlow, shim)
    const backend = join(shimDir, 'native-backend.py')
    // A tiny stand-in backend that echoes argv and fails on `boom`.
    writeFileSync(backend, [
      'import json, sys',
      'if "boom" in sys.argv[1:]:',
      '    print("backend exploded", file=sys.stderr)',
      '    raise SystemExit(7)',
      'print(json.dumps({"argv": sys.argv[1:], "cwd_pythonpath": "PYTHONPATH" in __import__("os").environ}))',
      '',
    ].join('\n'), 'utf8')
    const python = findPython()
    assert.ok(python, 'expected a python interpreter for the spawn tests')
    process.env.WEFLOW_NATIVE_PYTHON = python
    const ctx = { kind: 'node', command: process.execPath, prefix: [shim], display: shim }

    // --version never touches the interpreter.
    assert.equal(runWeFlow(ctx, ['--version']).stdout.trim(), 'native-4.2')

    const res = runWeFlow(ctx, ['check', '--json'])
    const data = JSON.parse(res.stdout)
    assert.deepEqual(data.argv, ['check', '--json'])
    assert.equal(res.status, 0)

    assert.throws(
      () => runWeFlow(ctx, ['media', 'boom', '--json']),
      (error) => error.code === 'WEFLOW_EXIT_NONZERO' && /backend exploded/.test(error.message) && error.details.status === 7,
    )
    // Read-only guard still applies before any spawn.
    assert.throws(() => runWeFlow(ctx, ['send', 'x']), (error) => error.code === 'WEFLOW_READ_ONLY_VIOLATION')
  } finally {
    if (prevPython === undefined) delete process.env.WEFLOW_NATIVE_PYTHON
    else process.env.WEFLOW_NATIVE_PYTHON = prevPython
    ws.cleanup()
  }
})

function findPython() {
  for (const candidate of ['python', 'python3', 'py']) {
    const res = spawnSync(candidate, ['-c', 'print(1)'], { encoding: 'utf8', windowsHide: true })
    if (res.status === 0) {
      // `py` and `python` on Windows are launchers; resolve to a real path so
      // isFile() in resolveNativePython() accepts it.
      if (candidate === 'py') {
        const which = spawnSync('where', ['py'], { encoding: 'utf8', windowsHide: true })
        return which.status === 0 ? which.stdout.split(/\r?\n/)[0].trim() : ''
      }
      const which = spawnSync(process.platform === 'win32' ? 'where' : 'which', [candidate], { encoding: 'utf8', windowsHide: true })
      return which.status === 0 ? which.stdout.split(/\r?\n/)[0].trim() : ''
    }
  }
  return ''
}
