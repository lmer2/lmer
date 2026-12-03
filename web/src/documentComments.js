// Comments on an offered document (issue 770; docs/RUN-DOCUMENTS.md, "Comments").
// A comment is a draft on this device until it is sent; sending is one message to
// the session that offered the document, with the same text saved as a file in
// its upload store. Nothing is kept on the server.
import { reactive, ref } from 'vue'

import { answerRun, sendSessionInput, uploadSessionFile } from './api.js'

// One map of drafts: `<context key>\u0000<document name>` -> {version, owner,
// comments}. Keyed by the run (or Ratchet's project), not the session, because
// answering a question moves a run to another session.
const COMMENT_DRAFTS_STORAGE_KEY = 'lmer.documentComments'
// The bus refuses a longer message (MAX_TEXT_CHARS in lmer_cli/comms.py); an
// answer has the same cap.
export const MESSAGE_LIMIT = 16384
export const QUOTE_IN_MESSAGE = 600
export const COMMENT_IN_SUMMARY = 200
const SOURCE_LINES = /^(\d+)-(\d+)$/
const ATX = /^ {0,3}#{1,6}(?:[ \t]+(.*?))?[ \t]*#*[ \t]*$/
const SETEXT = /^ {0,3}(?:=+|-+)[ \t]*$/
const FENCE = /^ {0,3}(`{3,}|~{3,})/
// Quoted document text is made printable, not filtered against a list of the
// separators some consumer honours (review of !529, round 2). Line breaks become
// "\n" and every other control character but tab is written out as "\xNN", as
// the bus's own visible_controls does; the Unicode line and paragraph separators
// are breaks too. So the message, the saved file and an answer carry the same
// text, and nothing in it can start a line of its own.
const LINE_BREAK = /\r\n?|[\n\u0085\u2028\u2029]/g
const CONTROL = /[\u0000-\u0008\u000b-\u001f\u007f-\u009f]/g
const RUNS_OF_SPACE = /[\s\u0085]+/g
// Upload refusals after which the message still goes without its file: no store
// (409), over the size cap (413), a type this platform does not take (415).
const UPLOAD_FALLBACK = new Set([409, 413, 415])

export const drafts = reactive({})
export const storageProblem = ref('')
// The upload a failed message left behind, per draft: {target, file, reference},
// reused while the batch is unchanged so a retry does not store another copy.
const uploads = new Map()
let loaded = false
// The changes this tab made while its writes were failing (quota, private mode),
// in order: replayed over what storage holds, so other tabs' changes, to this
// document too, survive this tab's next good write (review of !529, round 3).
const unsaved = []

function wellFormed(draft) {
  return Boolean(draft && typeof draft === 'object' && Array.isArray(draft.comments)
    && draft.comments.every((comment) => comment && typeof comment.id === 'string' && typeof comment.text === 'string'))
}

// What storage holds now. Throws when it cannot be read.
function readStored() {
  const stored = JSON.parse(localStorage.getItem(COMMENT_DRAFTS_STORAGE_KEY) || '{}')
  const kept = {}
  for (const [key, draft] of Object.entries(stored && typeof stored === 'object' ? stored : {})) {
    if (wellFormed(draft)) kept[key] = draft
  }
  return kept
}

// This tab's map becomes `stored`, so a draft another tab sent or discarded
// leaves this one too.
function adopt(stored) {
  for (const key of Object.keys(drafts)) if (!(key in stored)) delete drafts[key]
  for (const [key, draft] of Object.entries(stored)) drafts[key] = draft
}

function applyTo(source, key, apply) {
  const next = apply(source[key] ? JSON.parse(JSON.stringify(source[key])) : null)
  if (next && next.comments.length) source[key] = next
  else delete source[key]
}

// What storage holds now with this tab's unwritten changes replayed over it;
// this tab's own map when storage cannot be read at all.
function current() {
  let stored
  try {
    stored = readStored()
  } catch {
    return JSON.parse(JSON.stringify(drafts))
  }
  for (const { key, apply } of unsaved) applyTo(stored, key, apply)
  return stored
}

function onStorage(event) {
  if (event.key !== null && event.key !== COMMENT_DRAFTS_STORAGE_KEY) return
  adopt(current())
}

export function loadDrafts() {
  load()
}

function load() {
  if (loaded) return
  loaded = true
  try {
    adopt(readStored())
  } catch {
    // A damaged entry is dropped; the next write replaces it.
  }
  if (typeof window !== 'undefined') window.addEventListener('storage', onStorage)
}

// One change to one draft, applied to what storage holds at that moment rather
// than to this tab's copy: two tabs never overwrite each other's drafts, and a
// draft another tab has sent is not written back (review of !529).
function change(key, apply) {
  load()
  const source = current()
  applyTo(source, key, apply)
  try {
    if (Object.keys(source).length) localStorage.setItem(COMMENT_DRAFTS_STORAGE_KEY, JSON.stringify(source))
    else localStorage.removeItem(COMMENT_DRAFTS_STORAGE_KEY)
    unsaved.length = 0
    storageProblem.value = ''
  } catch {
    unsaved.push({ key, apply })
    storageProblem.value = 'This browser would not keep these comments: they last until the page reloads.'
  }
  adopt(source)
}

// Tests start from an empty device.
export function forgetLoadedDrafts() {
  for (const key of Object.keys(drafts)) delete drafts[key]
  storageProblem.value = ''
  uploads.clear()
  unsaved.length = 0
  loaded = false
  if (typeof window !== 'undefined') window.removeEventListener('storage', onStorage)
}

// Only a document a run or Ratchet offers takes comments: an attachment belongs
// to its message, and an entry from nowhere has no one to send them to.
export function commentable(entry) {
  return Boolean(entry && entry.from === 'offer' && entry.key && entry.name)
}

function draftKey(entry) {
  return commentable(entry) ? `${entry.key}\u0000${entry.name}` : null
}

export function draftFor(entry) {
  load()
  const key = draftKey(entry)
  return key ? drafts[key] || null : null
}

// A draft written against another version of the document (issue 770, point 5).
export function draftIsStale(entry) {
  const draft = draftFor(entry)
  return Boolean(draft && draft.comments.length && entry.version && draft.version && draft.version !== entry.version)
}

function newId() {
  return `c-${Date.now().toString(36)}-${Math.random().toString(36).slice(2, 8)}`
}

// `place` is what placeInRendered/placeInText/placeOfBlock return, or
// `{whole: true}` for the document as a whole.
export function addComment(entry, place, text) {
  const key = draftKey(entry)
  if (!key || !text.trim()) return null
  const comment = {
    id: newId(),
    quote: place.whole ? '' : place.quote || '',
    startLine: place.startLine ?? null,
    endLine: place.endLine ?? null,
    heading: place.heading || '',
    block: place.whole ? 'document' : place.block || 'selection',
    text: text.trim(),
  }
  change(key, (draft) => {
    const next = draft || { version: entry.version || null, comments: [] }
    next.comments.push({ ...comment })
    return next
  })
  return comment.id
}

export function updateComment(entry, id, text) {
  const key = draftKey(entry)
  if (!key || !text.trim()) return false
  let found = false
  change(key, (draft) => {
    const comment = draft?.comments.find((each) => each.id === id)
    if (comment) {
      comment.text = text.trim()
      found = true
    }
    return draft
  })
  return found
}

export function removeComment(entry, id) {
  const key = draftKey(entry)
  if (key) change(key, (draft) => draft && { ...draft, comments: draft.comments.filter((comment) => comment.id !== id) })
}

export function discardDraft(entry) {
  const key = draftKey(entry)
  if (key) change(key, () => null)
}

// What was sent goes, and only that: a comment added, or one edited, while the
// request was out stays pending.
function removeSent(entry, sent) {
  const key = draftKey(entry)
  const gone = new Set(sent.map((comment) => `${comment.id}\u0000${comment.text}`))
  change(key, (draft) => draft && { ...draft, comments: draft.comments.filter((comment) => !gone.has(`${comment.id}\u0000${comment.text}`)) })
}

// The operator chose to look at the new version and keep the comments.
export function adoptVersion(entry) {
  const key = draftKey(entry)
  if (key) change(key, (draft) => draft && { ...draft, version: entry.version || null })
}

// --- where a comment sits ----------------------------------------------------

export function linesOf(element) {
  const match = SOURCE_LINES.exec(element?.getAttribute?.('data-source-lines') || '')
  return match ? [Number(match[1]), Number(match[2])] : null
}

function elementOf(node) {
  return node?.nodeType === 1 ? node : node?.parentElement || null
}

export function linedBlock(node, root) {
  for (let element = elementOf(node); element && element !== root; element = element.parentElement) {
    if (element.hasAttribute('data-source-lines')) return element
  }
  return null
}

// Characters of `element`'s text before (node, offset).
export function offsetIn(element, node, offset) {
  const range = element.ownerDocument.createRange()
  range.selectNodeContents(element)
  range.setEnd(node, offset)
  return range.toString().length
}

function newlines(text) {
  let count = 0
  for (let at = text.indexOf('\n'); at >= 0; at = text.indexOf('\n', at + 1)) count += 1
  return count
}

// A paragraph's start is its first line and its end its last; inside code the
// line is counted, from the line after a fence's opener or from an indented
// block's first line.
function lineAt(element, node, offset, edge) {
  const [start, end] = linesOf(element)
  const first = element.tagName === 'CODE' ? start + 1 : element.tagName === 'PRE' ? start : null
  if (first === null) return edge === 'start' ? start : end
  const line = first + newlines(element.textContent.slice(0, offsetIn(element, node, offset)))
  return Math.max(start, Math.min(end, line))
}

// Lines by the quote's one occurrence in the source; none when it is absent or
// ambiguous.
export function searchLines(source, quote) {
  if (!quote) return null
  const at = source.indexOf(quote)
  if (at < 0 || source.indexOf(quote, at + 1) >= 0) return null
  const startLine = newlines(source.slice(0, at)) + 1
  return [startLine, startLine + newlines(quote)]
}


// The last heading at or above `line` (1-based), outside code fences.
export function headingAbove(source, line) {
  const lines = source.split('\n')
  let heading = ''
  let fence = null
  for (let index = 0; index < Math.min(line, lines.length); index += 1) {
    const text = lines[index]
    const opener = FENCE.exec(text)
    if (fence) {
      if (opener && opener[1][0] === fence[0] && opener[1].length >= fence.length) fence = null
      continue
    }
    if (opener) {
      fence = opener[1]
      continue
    }
    const atx = ATX.exec(text)
    if (atx) {
      heading = (atx[1] || '').trim()
    } else if (/\S/.test(text) && index + 1 < lines.length && SETEXT.test(lines[index + 1])
        && !/^ {0,3}[-*_]/.test(text)) {
      heading = text.trim()
    }
  }
  return heading
}

function headingInDom(root, node) {
  let heading = ''
  for (const element of root.querySelectorAll('h1, h2, h3, h4, h5, h6')) {
    if (element.compareDocumentPosition(node) & Node.DOCUMENT_POSITION_FOLLOWING) heading = element.textContent.trim()
  }
  return heading
}

function placed(quote, lines, heading, block) {
  return {
    quote,
    startLine: lines ? lines[0] : null,
    endLine: lines ? lines[1] : null,
    heading,
    block,
  }
}

// A selection in the rendered view: lines from the marked blocks it starts and
// ends in, else by the quote (a drawn chart carries no lines).
export function placeInRendered(range, root, source) {
  const quote = range.toString().trim()
  const startBlock = linedBlock(range.startContainer, root)
  const endBlock = linedBlock(range.endContainer, root)
  let lines = null
  if (startBlock && endBlock) {
    const a = lineAt(startBlock, range.startContainer, range.startOffset, 'start')
    const b = lineAt(endBlock, range.endContainer, range.endOffset, 'end')
    lines = [Math.min(a, b), Math.max(a, b)]
  } else {
    lines = searchLines(source, quote)
  }
  const heading = lines ? headingAbove(source, lines[0]) : headingInDom(root, range.startContainer)
  return placed(quote, lines, heading, 'selection')
}

// A selection in text drawn as it is (the source view, code, plain text):
// `element`'s text is the file's, so the lines are counted.
export function placeInText(range, element, source, { markdown = false } = {}) {
  const quote = range.toString().trim()
  const start = offsetIn(element, range.startContainer, range.startOffset)
  const end = offsetIn(element, range.endContainer, range.endOffset)
  // A selection that ends just after a newline ends on the line before it.
  const last = end > start ? end - 1 : start
  const lines = [newlines(source.slice(0, start)) + 1, newlines(source.slice(0, last)) + 1]
  const heading = markdown ? headingAbove(source, lines[0]) : ''
  return placed(quote, lines, heading, 'selection')
}

// A tapped block of the rendered view (issue 770, point 7).
export function placeOfBlock(element, source) {
  const lines = linesOf(element)
  return placed(element.textContent.trim(), lines, lines ? headingAbove(source, lines[0]) : '', 'block')
}

// --- what is sent ------------------------------------------------------------

// Comments with lines by where they start, then the ones without, then those on
// the whole document; the order made breaks ties.
export function ordered(comments) {
  const rank = (comment) => (comment.block === 'document' ? 2 : comment.startLine == null ? 1 : 0)
  return comments
    .map((comment, index) => ({ comment, index }))
    .sort((a, b) => rank(a.comment) - rank(b.comment)
      || (a.comment.startLine ?? 0) - (b.comment.startLine ?? 0)
      || a.index - b.index)
    .map(({ comment }) => comment)
}

// Document text inside a label is one line, so nothing in a heading or a file
// name can start a line of its own in the message (review of !529).
function printable(text) {
  return text.replace(CONTROL, (char) => `\\x${char.charCodeAt(0).toString(16).padStart(2, '0')}`)
}

function oneLine(text) {
  return printable(String(text || '').replace(RUNS_OF_SPACE, ' ').trim())
}

export function placeLabel(comment) {
  if (comment.block === 'document') return 'whole document'
  const parts = []
  const heading = oneLine(comment.heading)
  if (heading) parts.push(`§ ${heading}`)
  if (comment.startLine == null) parts.push('lines not resolved')
  else if (comment.endLine == null || comment.endLine === comment.startLine) parts.push(`line ${comment.startLine}`)
  else parts.push(`lines ${comment.startLine}-${comment.endLine}`)
  return parts.join(' · ')
}

// On code points, so a cut never splits a surrogate pair: the bus cannot encode
// a lone half (review of !529, round 2).
function cut(text, limit) {
  if (text.length <= limit) return text
  const points = Array.from(text)
  return points.length > limit ? `${points.slice(0, limit).join('')}…` : text
}

// Every line of quoted document text starts with "> " and holds nothing but
// printable characters and tabs.
export function quoted(text) {
  return printable(text.replace(LINE_BREAK, '\n')).split('\n').map((line) => `> ${line}`).join('\n')
}

function header(name, count, { reference, unsaved }) {
  const first = `Comments on ${oneLine(name)} (${count}), in document order.`
  if (reference) return `${first} Also saved as\n${reference}`
  if (unsaved) return `${first} (not saved as a file: ${oneLine(unsaved)})`
  return first
}

// The whole batch: the saved file (quotes in full) or the message (quotes cut).
export function batchText(name, comments, { reference = '', unsaved = '', quoteLimit = Infinity } = {}) {
  const list = ordered(comments)
  const sections = list.map((comment, index) => {
    const lines = [`## ${index + 1}. ${oneLine(name)} · ${placeLabel(comment)}`]
    if (comment.quote) lines.push(quoted(cut(comment.quote, quoteLimit)))
    lines.push(comment.text)
    return lines.join('\n\n')
  })
  return [header(name, list.length, { reference, unsaved }), ...sections].join('\n\n') + '\n'
}

// One line per comment, for a batch too long to send whole: the file has it all.
export function summaryText(name, comments, { reference }) {
  const list = ordered(comments)
  const lines = list.map((comment, index) => `${index + 1}. ${placeLabel(comment)}: ${cut(oneLine(comment.text), COMMENT_IN_SUMMARY)}`)
  return [header(name, list.length, { reference }), lines.join('\n'), 'The full batch is in the saved file.'].join('\n\n') + '\n'
}

export function messageText(name, comments, { reference = '', unsaved = '' } = {}) {
  const whole = batchText(name, comments, { reference, unsaved, quoteLimit: QUOTE_IN_MESSAGE })
  if (whole.length <= MESSAGE_LIMIT) return whole
  if (!reference) {
    throw new Error(`these comments come to ${whole.length} characters, over the ${MESSAGE_LIMIT} a message holds, and there is no saved file to point to`)
  }
  const summary = summaryText(name, comments, { reference })
  if (summary.length > MESSAGE_LIMIT) {
    throw new Error(`even one line per comment comes to ${summary.length} characters, over the ${MESSAGE_LIMIT} a message holds`)
  }
  return summary
}

// Where Send goes, or why it cannot: '' when it can.
export function deliveryProblem(entry) {
  const delivery = entry?.delivery?.()
  if (!delivery) return 'there is nobody to send these to'
  if (delivery.live && delivery.target) return ''
  // The answer route refuses a moved run until its project is confirmed, which
  // is the answer box's to ask (review of !529).
  if (delivery.run?.confirm_project) return 'this run moved; confirm its project in the answer box first'
  if (delivery.run) return ''
  return entry.source === 'assistant'
    ? `${entry.owner || 'it'} is not running, so there is nobody to send these to`
    : 'this run has no live session to send to'
}

// A run stopped on a question has nothing running to read a message: the comments
// become its answer (operator decision on issue 770's interview).
export function sendLabel(entry) {
  const delivery = entry?.delivery?.()
  return delivery && !(delivery.live && delivery.target) && delivery.run ? 'Send as the answer to its question' : 'Send'
}

function base64Text(text) {
  const bytes = new TextEncoder().encode(text)
  let binary = ''
  for (let at = 0; at < bytes.length; at += 0x8000) binary += String.fromCharCode(...bytes.subarray(at, at + 0x8000))
  return btoa(binary)
}

// Upload the batch, then one message naming it; or, for a stopped run, the answer.
// Only the comments sent leave the draft, once the message or answer was accepted.
export async function sendComments(entry) {
  const sent = (draftFor(entry)?.comments || []).map((comment) => ({ ...comment }))
  if (!sent.length) return null
  const problem = deliveryProblem(entry)
  if (problem) throw new Error(problem)
  const delivery = entry.delivery()
  const workspaceId = entry.workspace ?? undefined
  const key = draftKey(entry)
  let result
  if (delivery.live && delivery.target) {
    const file = batchText(entry.name, sent)
    const earlier = uploads.get(key)
    let reference = earlier && earlier.target === delivery.target && earlier.file === file ? earlier.reference : ''
    let unsaved = ''
    if (!reference) {
      try {
        const reply = await uploadSessionFile(delivery.target, {
          name: `comments-${entry.name}.txt`, data: base64Text(file), workspaceId,
        })
        reference = reply?.reference || ''
        if (reference) uploads.set(key, { target: delivery.target, file, reference })
        else unsaved = 'the upload store gave no reference'
      } catch (exc) {
        // The file is a copy and the message is the delivery: a store that is
        // missing or refuses this file does not stop the message.
        if (!UPLOAD_FALLBACK.has(exc?.status)) throw exc
        unsaved = exc.message || 'the upload store refused it'
      }
    }
    const text = messageText(entry.name, sent, { reference, unsaved })
    result = await sendSessionInput(delivery.target, text, { sanitize: true, workspaceId })
  } else {
    result = await answerRun(delivery.run, messageText(entry.name, sent))
  }
  uploads.delete(key)
  removeSent(entry, sent)
  return result
}
