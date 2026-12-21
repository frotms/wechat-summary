#!/usr/bin/env node
/**
 * weflow-cli-compatible shim backed by the native Python reader.
 *
 * The Node orchestrator (`wechat-export.mjs`) only needs a small command
 * surface: check / sessions / contacts / media / export. This shim forwards
 * those to `native-backend.py`, so Level 2 4.2 exports do not require a
 * globally installed weflow-cli.
 */
import { spawnSync } from 'node:child_process'
import { existsSync } from 'node:fs'
import { dirname, join } from 'node:path'
import { fileURLToPath } from 'node:url'

const HERE = dirname(fileURLToPath(import.meta.url))
const BACKEND = join(HERE, 'native-backend.py')
const args = process.argv.slice(2)

// `--version` is answered by the shim itself; spawning Python just to print
// a constant costs ~0.7-1 s on every export.
if (args[0] === '--version' || args[0] === '-v') {
  process.stdout.write('native-4.2\n')
  process.exit(0)
}

function python() {
  return process.env.WEFLOW_NATIVE_PYTHON
    || join(process.env.USERPROFILE || '', '.weflow-cli', 'venv', 'Scripts', 'python.exe')
}

const command = python()
if (!existsSync(command)) {
  console.error(`native backend: Python 不存在: ${command}`)
  process.exit(3)
}

// Drop any host-injected PYTHONPATH (e.g. an IDE's sitecustomize shim):
// the backend only needs the venv + scripts dir, and loading foreign path
// hooks adds ~0.2 s to every spawn.
const childEnv = { ...process.env, PYTHONIOENCODING: 'utf-8', PYTHONUTF8: '1' }
delete childEnv.PYTHONPATH

const res = spawnSync(command, [BACKEND, ...args], {
  stdio: 'inherit',
  windowsHide: true,
  env: childEnv,
})
if (res.error) {
  console.error(`native backend: ${res.error.message}`)
  process.exit(4)
}
process.exit(res.status ?? 1)
