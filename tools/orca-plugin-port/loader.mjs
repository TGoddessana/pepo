// Lets Node run orca's TypeScript sources just far enough to call the functions that build its
// in-agent plugin sources (tools/orca-plugin-port/port.py). Relative imports get their ".ts",
// packages orca depends on (zod, jsonc-parser ...) become stand-ins that accept any call, and a
// module Node cannot strip types from is replaced by stand-ins for its exports. Nothing here is
// part of pepo at run time.
import { existsSync, statSync, readFileSync } from 'node:fs'
import { fileURLToPath, pathToFileURL } from 'node:url'
import { resolve as presolve, dirname } from 'node:path'
import { builtinModules } from 'node:module'
export async function resolve(specifier, context, next) {
  if ((specifier.startsWith('./') || specifier.startsWith('../')) && context.parentURL) {
    const base = presolve(dirname(fileURLToPath(context.parentURL)), specifier)
    for (const cand of [base + '.ts', base + '/index.ts', base]) {
      if (existsSync(cand) && statSync(cand).isFile()) return { url: pathToFileURL(cand).href, shortCircuit: true }
    }
  }
  if (!specifier.startsWith('.') && !specifier.startsWith('/') && !specifier.startsWith('node:') && !specifier.startsWith('file:') && !builtinModules.includes(specifier) && context.parentURL && context.parentURL.includes('/tmp/orca/')) {
    return { url: 'stub:' + specifier + '?p=' + encodeURIComponent(context.parentURL), shortCircuit: true }
  }
  return next(specifier, context)
}
async function loadInner(url, context, next) {
  if (url.startsWith('stub:')) {
    const [spec, q] = url.slice(5).split('?p=')
    const parent = fileURLToPath(decodeURIComponent(q))
    const src = readFileSync(parent, 'utf8')
    const names = new Set()
    const re = /import\s+(type\s+)?([^;]*?)\s+from\s+['"]([^'"]+)['"]/gs
    let m
    while ((m = re.exec(src))) {
      if (m[3] !== spec || m[1]) continue
      const braces = /\{([^}]*)\}/s.exec(m[2])
      if (braces) for (const part of braces[1].split(',')) { const n = part.trim().split(/\s+as\s+/)[0].trim(); if (n && !n.startsWith('type ')) names.add(n) }
    }
    const nsre = /import\s+\*\s+as\s+([A-Za-z0-9_$]+)\s+from\s+['"]([^'"]+)['"]/g
    while ((m = nsre.exec(src))) {
      if (m[2] !== spec) continue
      const use = new RegExp('\\b' + m[1] + '\\s*\\.\\s*([A-Za-z0-9_$]+)', 'g')
      let u
      while ((u = use.exec(src))) names.add(u[1])
    }
    let code = 'const h = { get: (t, k) => k === Symbol.toPrimitive ? () => "" : P, apply: () => P, construct: () => P };\nconst P = new Proxy(function(){}, h);\nexport default P;\n'
    for (const n of names) code += `export { P as ${n} };\n`
    return { format: 'module', source: code, shortCircuit: true }
  }
  return next(url, context)
}
import { stripTypeScriptTypes } from 'node:module'
const _load = (u,c,n) => loadInner(u,c,n)
export async function load(url, context, next) {
  if (url.startsWith('file:') && url.includes('/tmp/orca/') && url.endsWith('.ts')) {
    const src = readFileSync(fileURLToPath(url), 'utf8')
    try { stripTypeScriptTypes(src) } catch {
      let code = 'const h = { get: (t, k) => k === Symbol.toPrimitive ? () => "" : P, apply: () => P, construct: () => P };\nconst P = new Proxy(function(){}, h);\nexport default P;\n'
      const re = /export\s+(?:async\s+)?(?:const|function\*?|class|let)\s+([A-Za-z0-9_$]+)/g
      let m; const seen = new Set()
      while ((m = re.exec(src))) if (!seen.has(m[1])) { seen.add(m[1]); code += `export const ${m[1]} = P;\n` }
      return { format: 'module', source: code, shortCircuit: true }
    }
  }
  return _load(url, context, next)
}
