// Records what code ends up in the built bundle, for the release build's
// third-party licence notice (ci/build_ui_bundle.py). Inert unless
// LMER_UI_PACKAGES_OUT names the file to write, so `npm run build` and
// `lmer platform setup-ui` are unchanged.
import fs from 'node:fs'

export const ENV_PACKAGES_OUT = 'LMER_UI_PACKAGES_OUT'

// Helpers the build tools inject as virtual modules, credited to the package
// that ships them. vite bundles @rollup/plugin-commonjs and lists it in its own
// LICENSE.md. A virtual module not matched here is reported, and the build
// script fails on it.
export const VIRTUAL_HELPERS = [
  [/^\0vite\//, 'node_modules/vite'],
  [/^\0commonjs/, 'node_modules/vite'],
  [/^\0plugin-vue:/, 'node_modules/@vitejs/plugin-vue'],
]

// The directory of the package a module id belongs to, relative to the web
// root (`node_modules/a/node_modules/@s/b`): the innermost package, so a
// nested copy is credited with its own version, not its parent's.
export function packageDir(id) {
  const start = id.search(/[\\/]node_modules[\\/]/)
  if (start < 0) return null
  const segments = id.slice(start + 1).split(/[?#]/)[0].split(/[\\/]/)
  let end = 0
  for (let i = 0; i < segments.length - 1; i++) {
    if (segments[i] !== 'node_modules') continue
    const scoped = segments[i + 1].startsWith('@')
    const last = i + (scoped ? 2 : 1)
    if (last >= segments.length || !segments[last]) break
    end = last + 1
    i = last
  }
  return end ? segments.slice(0, end).join('/') : null
}

// Query names under which vite bundles a module as a web worker, in a build of
// its own that does not run this plugin. With `inline` no file is emitted, so
// only the importing id shows the worker is there.
export const WORKER_QUERIES = ['worker', 'sharedworker', 'worker_file']

export function isWorker(id) {
  const query = id.split('?').slice(1).join('&').split('#')[0]
  return query.split('&').some((param) => WORKER_QUERIES.includes(param.split('=')[0]))
}

// What a module id is credited to: a package dir, `{ worker: id }` for a
// worker this plugin cannot see into, `{ unknown: id }` for a virtual module
// nobody ships, or null for the project's own sources.
export function creditFor(id) {
  if (isWorker(id)) return { worker: id }
  const dir = packageDir(id)
  if (dir) return dir
  if (!id.startsWith('\0')) return null
  for (const [pattern, owner] of VIRTUAL_HELPERS) {
    if (pattern.test(id)) return owner
  }
  return { unknown: id }
}

export function bundledPackages(env = process.env) {
  const out = (env[ENV_PACKAGES_OUT] || '').trim()
  return {
    name: 'lmer-bundled-packages',
    apply: 'build',
    generateBundle(_options, bundle) {
      if (!out) return
      const packages = new Set()
      const unknown = new Set()
      const workers = new Set()
      const chunks = []
      for (const chunk of Object.values(bundle)) {
        if (chunk.type !== 'chunk') continue
        chunks.push(chunk.fileName)
        for (const id of Object.keys(chunk.modules)) {
          const credit = creditFor(id)
          if (typeof credit === 'string') packages.add(credit)
          else if (credit?.worker) workers.add(credit.worker)
          else if (credit) unknown.add(credit.unknown)
        }
      }
      const report = {
        packages: [...packages].sort(),
        unknown_virtual: [...unknown].sort(),
        workers: [...workers].sort(),
        chunks: chunks.sort(),
      }
      fs.writeFileSync(out, JSON.stringify(report, null, 1) + '\n')
    },
  }
}
