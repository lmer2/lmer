// What a file is, as far as an icon is concerned (issue 702). A hint from the
// name only: what the viewer renders is decided from the bytes the daemon serves.
import {
  mdiCodeBraces, mdiCodeJson, mdiFileDocumentOutline, mdiFileOutline, mdiFilePdfBox,
  mdiImageOutline, mdiLanguageMarkdownOutline, mdiLanguagePython,
} from '@mdi/js'

const EXTENSIONS = {
  markdown: ['md', 'markdown'],
  image: ['png', 'jpg', 'jpeg', 'gif', 'webp'],
  json: ['json'],
  pdf: ['pdf'],
  text: ['txt', 'log', 'csv'],
  code: [
    'py', 'js', 'mjs', 'cjs', 'ts', 'vue', 'yaml', 'yml', 'toml', 'sh', 'bash', 'sql', 'diff',
    'patch', 'css', 'html', 'htm', 'xml', 'svg', 'go', 'rs', 'ini', 'cfg', 'conf', 'jinja2', 'j2',
  ],
}

export function kindOf(name) {
  const lower = String(name || '').toLowerCase()
  if (lower === 'dockerfile' || lower.startsWith('dockerfile.')) return 'code'
  const dot = lower.lastIndexOf('.')
  const extension = dot > 0 ? lower.slice(dot + 1) : ''
  for (const [kind, extensions] of Object.entries(EXTENSIONS)) {
    if (extensions.includes(extension)) return kind
  }
  return 'file'
}

export function iconFor(name, kind) {
  const resolved = kind || kindOf(name)
  if (resolved === 'markdown') return mdiLanguageMarkdownOutline
  if (resolved === 'image') return mdiImageOutline
  if (resolved === 'json') return mdiCodeJson
  if (resolved === 'pdf') return mdiFilePdfBox
  if (resolved === 'text') return mdiFileDocumentOutline
  if (resolved === 'code') return String(name).toLowerCase().endsWith('.py') ? mdiLanguagePython : mdiCodeBraces
  return mdiFileOutline
}

export function humanBytes(count) {
  if (typeof count !== 'number' || count < 0) return ''
  if (count < 1024) return `${count} B`
  if (count < 1024 * 1024) return `${(count / 1024).toFixed(1)} KB`
  return `${(count / (1024 * 1024)).toFixed(1)} MB`
}
