// node --no-warnings --import ./register.mjs render.mjs <orca checkout> <out dir>
// Writes the plugin sources orca 19f0a42 would install, exactly as its own functions build them.
import { mkdirSync, writeFileSync } from 'node:fs'
import { join } from 'node:path'

const [orca, out] = process.argv.slice(2)
if (!orca || !out) throw new Error('usage: render.mjs <orca checkout> <out dir>')
const main = join(orca, 'src', 'main') + '/'
mkdirSync(out, { recursive: true })
const write = (name, text) => writeFileSync(join(out, name), text)

const amp = await import(main + 'amp/agent-status-plugin-source.ts')
write('amp.ts', amp.getAmpPluginSource())

const hermes = await import(main + 'hermes/hermes-managed-plugin-source.ts')
write('hermes-plugin.yaml', hermes.getPluginManifest())
write('hermes-init.py', hermes.getPluginInitSource())

const oc = await import(main + 'opencode/status-hooks/plugin-source/status-plugin-module-source.ts')
write('opencode.js', oc.getOpenCodePluginSource())
write('opencode2.js', oc.getOpenCode2PluginSource())
// mimo/hook-service.ts: getOpenCodeFamilyPluginSource('/hook/mimo-code', { emitSessionStart: false })
write('mimo-code.js', oc.getOpenCodeFamilyPluginSource('/hook/mimo-code', { emitSessionStart: false }))

const pi = await import(main + 'pi/managed-extensions/agent-status/agent-status-extension-source.ts')
for (const kind of ['pi', 'omp', 'prime-agent']) {
  write(`pi-${kind}.ts`, pi.getPiAgentStatusExtensionSource(kind))
}
