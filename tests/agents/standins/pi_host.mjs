// A stand-in for Pi and OMP: it loads the extension named by `--extension <file>` (or the file
// given as $PI_HOST_EXTENSION, for the agents that keep it in their own extensions folder), calls
// its default export with an extension API, and fires the events of one turn.
import { mkdtempSync, copyFileSync, writeFileSync } from 'node:fs'
import { tmpdir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

const args = process.argv.slice(2)
const at = args.indexOf('--extension')
const extension = at >= 0 ? args[at + 1] : process.env.PI_HOST_EXTENSION
if (!extension) { console.log('no extension given'); process.exit(3) }
const work = mkdtempSync(join(tmpdir(), 'pi-host-'))
writeFileSync(join(work, 'package.json'), '{"type":"module"}')
copyFileSync(extension, join(work, 'ext.ts'))
const mod = await import(pathToFileURL(join(work, 'ext.ts')).href)
const handlers = {}
const pi = { on: (name, handler) => { (handlers[name] ??= []).push(handler) } }
mod.default(pi)
let idle = true
const manager = { getSessionId: () => 'pi-session-1', getSessionFile: () => join(work, 'session.jsonl'), getHeader: () => ({}) }
const ctx = { sessionManager: manager, isIdle: () => idle, hasPendingMessages: () => false, ui: {} }
const fire = async (name, event = {}) => {
  for (const handler of handlers[name] ?? []) await handler(event, ctx)
  await new Promise((r) => setTimeout(r, Number(process.env.HOST_STEP_MS || 150)))
}
await fire('session_start', { reason: 'startup' })
idle = false
await fire('before_agent_start', { prompt: 'add a test' })
await fire('agent_start', {})
await fire('tool_execution_start', { toolCallId: 't1', toolName: 'bash', args: { command: 'npm test' } })
await fire('tool_execution_end', { toolCallId: 't1', toolName: 'bash', result: { content: [{ type: 'text', text: 'ok' }] }, isError: false })
await fire('message_end', { message: { role: 'assistant', content: [{ type: 'text', text: 'Added the test.' }] } })
idle = true
await fire('agent_end', { messages: [{ role: 'assistant', content: [{ type: 'text', text: 'Added the test.' }] }] })
await new Promise((r) => setTimeout(r, 1500))
console.log('host done')
await new Promise((r) => setTimeout(r, 30000))
