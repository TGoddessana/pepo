// A stand-in for Amp: it loads every plugin in ~/.config/amp/plugins the way Amp does (the default
// export is called with the plugin API) and fires the events of one thread.
import { readdirSync, mkdtempSync, copyFileSync, writeFileSync, readFileSync } from 'node:fs'
import { homedir, tmpdir } from 'node:os'
import { join } from 'node:path'
import { pathToFileURL } from 'node:url'

const dir = process.env.AMP_HOST_PLUGINS || join(homedir(), '.config', 'amp', 'plugins')
const work = mkdtempSync(join(tmpdir(), 'amp-host-'))
writeFileSync(join(work, 'package.json'), '{"type":"module"}')
const handlers = {}
const amp = { on: (name, handler) => { (handlers[name] ??= []).push(handler) } }
for (const name of readdirSync(dir).filter((n) => n.endsWith('.ts'))) {
  // the type-only import of Amp's own package has nothing to resolve to here
  const source = readFileSync(join(dir, name), 'utf8').replace(/^import type .*$/m, '')
  writeFileSync(join(work, name), source)
  const mod = await import(pathToFileURL(join(work, name)).href)
  mod.default(amp)
}
const fire = async (name, event) => {
  const results = []
  for (const handler of handlers[name] ?? []) results.push(await handler(event))
  await new Promise((r) => setTimeout(r, Number(process.env.HOST_STEP_MS || 150)))
  return results
}
const thread = { id: 'T-1' }
await fire('session.start', { thread })
await fire('agent.start', { thread, id: 'a1', message: 'rename the module' })
const allowed = await fire('tool.call', { thread, toolUseID: 'u1', tool: 'Bash', input: { cmd: 'git mv a b' } })
if (allowed[0]?.action !== 'allow') { console.log('tool.call was not allowed'); process.exit(4) }
await fire('tool.result', { thread, toolUseID: 'u1', tool: 'Bash', input: { cmd: 'git mv a b' }, status: 'done', output: 'ok' })
await fire('agent.end', { thread, id: 'a1', message: 'Renamed.', status: process.env.AMP_HOST_END || 'done' })
await new Promise((r) => setTimeout(r, 1500))
console.log('host done')
await new Promise((r) => setTimeout(r, 30000))
