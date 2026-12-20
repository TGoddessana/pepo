// A stand-in for OpenCode (and MiMo Code): it loads the status plugin the way OpenCode loads a
// plugin from a config folder's plugins/ (import the module, call its server() with a client),
// then sends the bus events of one turn. Used by tests/agents/test_r2_plugins.py.
//   node opencode_host.mjs            (reads $OPENCODE_CONFIG_DIR or $MIMOCODE_CONFIG_DIR)
import { readdirSync, copyFileSync, mkdtempSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

const dir = process.env.OPENCODE_CONFIG_DIR || process.env.MIMOCODE_CONFIG_DIR
const file = readdirSync(join(dir, 'plugins')).find((n) => /^pepo-.*-status\.js$/.test(n))
// OpenCode runs plugins as ES modules (Bun); Node needs to be told the same.
const work = mkdtempSync(join(tmpdir(), 'oc-host-'))
writeFileSync(join(work, 'package.json'), '{"type":"module"}')
copyFileSync(join(dir, 'plugins', file), join(work, file))
const mod = await import(pathToFileURL(join(work, file)).href)
const plugin = mod.default
const sessions = { ses_root: { id: 'ses_root' }, ses_child: { id: 'ses_child', parentID: 'ses_root' } }
const client = {
  session: {
    get: async ({ path }) => ({ data: sessions[path.id] }),
    list: async () => ({ data: Object.values(sessions) }),
    status: async () => ({ data: {} }),
  },
}
const factory = typeof plugin === 'function' ? plugin : plugin.server
const hooks = await factory({ client })
const send = async (type, properties) => {
  await hooks.event({ event: { type, properties } })
  await new Promise((r) => setTimeout(r, Number(process.env.HOST_STEP_MS || 150)))
}
const scenario = process.env.HOST_SCENARIO || 'turn'
await send('session.created', { info: { id: 'ses_root' } })
await send('message.updated', { info: { id: 'msg_u', role: 'user', sessionID: 'ses_root' } })
await send('message.part.updated', { part: { type: 'text', text: 'fix the bug', messageID: 'msg_u', sessionID: 'ses_root' }, sessionID: 'ses_root' })
await send('session.status', { sessionID: 'ses_root', status: { type: 'busy' } })
if (scenario === 'permission') {
  await send('permission.asked', { id: 'per_1', sessionID: 'ses_root', permission: 'bash', patterns: ['rm -rf build'], metadata: { command: 'rm -rf build' } })
  await new Promise((r) => setTimeout(r, Number(process.env.HOST_HOLD_MS || 1500)))
  await send('permission.replied', { sessionID: 'ses_root', requestID: 'per_1', reply: 'once' })
  await send('session.status', { sessionID: 'ses_root', status: { type: 'busy' } })
}
await send('message.updated', { info: { id: 'msg_a', role: 'assistant', sessionID: 'ses_root' } })
await send('message.part.updated', { part: { type: 'text', text: 'The bug is fixed.', messageID: 'msg_a', sessionID: 'ses_root' }, sessionID: 'ses_root' })
await new Promise((r) => setTimeout(r, 700))
await send('session.status', { sessionID: 'ses_root', status: { type: 'idle' } })
await send('session.idle', { sessionID: 'ses_root' })
await new Promise((r) => setTimeout(r, 1500))
console.log('host done')
await new Promise((r) => setTimeout(r, 30000))
