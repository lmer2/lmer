// Syntax highlighting for the document viewer (issue 702). Only DocumentViewer
// imports this, and it is loaded with defineAsyncComponent, so highlight.js stays
// in the viewer's chunk. Markdown.vue still sanitises what it returns.
import hljs from 'highlight.js/lib/core'
import bash from 'highlight.js/lib/languages/bash'
import css from 'highlight.js/lib/languages/css'
import diff from 'highlight.js/lib/languages/diff'
import dockerfile from 'highlight.js/lib/languages/dockerfile'
import go from 'highlight.js/lib/languages/go'
import ini from 'highlight.js/lib/languages/ini'
import javascript from 'highlight.js/lib/languages/javascript'
import json from 'highlight.js/lib/languages/json'
import markdown from 'highlight.js/lib/languages/markdown'
import python from 'highlight.js/lib/languages/python'
import rust from 'highlight.js/lib/languages/rust'
import sql from 'highlight.js/lib/languages/sql'
import typescript from 'highlight.js/lib/languages/typescript'
import xml from 'highlight.js/lib/languages/xml'
import yaml from 'highlight.js/lib/languages/yaml'

const LANGUAGES = { bash, css, diff, dockerfile, go, ini, javascript, json, markdown, python, rust, sql, typescript, xml, yaml }
for (const [name, language] of Object.entries(LANGUAGES)) hljs.registerLanguage(name, language)

// Highlighting a very large file costs more than it shows; it is shown plain.
export const MAX_HIGHLIGHT_CHARS = 512 * 1024

// A Map, so a name such as `constructor` finds nothing inherited.
const BY_EXTENSION = new Map(Object.entries({
  py: 'python', js: 'javascript', mjs: 'javascript', cjs: 'javascript', ts: 'typescript',
  vue: 'xml', html: 'xml', htm: 'xml', xml: 'xml', svg: 'xml', json: 'json', yaml: 'yaml',
  yml: 'yaml', toml: 'ini', ini: 'ini', cfg: 'ini', conf: 'ini', sh: 'bash', bash: 'bash',
  sql: 'sql', diff: 'diff', patch: 'diff', css: 'css', go: 'go', rs: 'rust', md: 'markdown',
}))

// The language for a file name, or null when it is not code this viewer knows.
export function languageFor(name) {
  const lower = String(name || '').toLowerCase()
  if (lower === 'dockerfile' || lower.startsWith('dockerfile.')) return 'dockerfile'
  const dot = lower.lastIndexOf('.')
  return dot > 0 ? BY_EXTENSION.get(lower.slice(dot + 1)) || null : null
}

// Markdown.vue's fence hook: highlighted markup, or '' to leave the fence plain.
export function highlight(code, language) {
  const name = String(language || '').toLowerCase()
  const resolved = hljs.getLanguage(name) ? name : BY_EXTENSION.get(name)
  if (!resolved || code.length > MAX_HIGHLIGHT_CHARS) return ''
  try {
    return hljs.highlight(code, { language: resolved, ignoreIllegals: true }).value
  } catch {
    // markdown-it does not catch a highlighter's error; a plain fence is the fallback.
    return ''
  }
}
