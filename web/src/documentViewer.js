// Which document the viewer shows (issues 702, 769). A module, not props: the
// strip, a chat turn's attachment card and Ratchet's drawer all open one, and
// all of them open it in the one viewer App.vue places.
import { reactive } from 'vue'

import { sessionDocumentUrl, sessionUploadUrl } from './api.js'

// `newer` is a later version of the open document that the strip has seen
// offered (issue 770, point 5); the viewer decides what to do with it.
export const viewer = reactive({ doc: null, newer: null })

// What a strip or a card is part of, provided by the run view and Ratchet's
// drawer: `{source, key, owner, workspace, delivery}`. `source` is 'run' or
// 'assistant', `key` is what comment drafts are filed under, `owner` names it in
// the viewer's title, and `delivery()` says where comments on its documents go
// (documentComments.js).
export const DOCUMENT_CONTEXT = Symbol('document context')
export const NO_CONTEXT = Object.freeze({ source: 'run', key: null, owner: '', workspace: null, delivery: null })

function fromContext(context) {
  const { source, key, owner, workspace, delivery } = { ...NO_CONTEXT, ...(context || {}) }
  return { source, key, owner, workspace, delivery }
}

// A strip row: `{session, name, bytes, changed, version, kind}`. `session` is the
// store holding the file, which can be an earlier session of the run.
export function documentEntry(row, context) {
  return { ...row, url: sessionDocumentUrl(row.session, row.name), from: 'offer', ...fromContext(context) }
}

// A message attachment: `{name, stored, bytes, media_type, session}`. Only one
// that names a file in its session's store can be opened.
export function attachmentEntry(attachment, context) {
  if (!attachment?.stored || !attachment?.session) return null
  return {
    session: attachment.session,
    name: attachment.name,
    bytes: attachment.bytes,
    changed: null,
    kind: null,
    url: sessionUploadUrl(attachment.session, attachment.stored),
    from: 'attachment',
    ...fromContext(context),
    delivery: null,
  }
}

export function openDocument(doc) {
  viewer.doc = doc
  viewer.newer = null
}

export function closeDocument() {
  viewer.doc = null
  viewer.newer = null
}

// Called by a strip for each row it lists: a row that is the open document
// offered again, under the same context, becomes `viewer.newer`.
export function noteDocumentVersion(row, context) {
  const open = viewer.doc
  if (!open || open.from !== 'offer' || !row?.version || open.name !== row.name) return
  if ((open.key ?? null) !== (context?.key ?? null) || open.source !== (context?.source ?? 'run')) return
  if (row.version === open.version || row.version === viewer.newer?.version) return
  viewer.newer = documentEntry(row, context)
}

// Ratchet's drawer closes its own documents when its project goes, and only those.
export function closeDocumentsFrom(source, workspace) {
  const doc = viewer.doc
  if (doc && doc.source === source && (workspace === undefined || doc.workspace === workspace)) closeDocument()
}

export function isOpen(doc) {
  return Boolean(viewer.doc && doc
    && viewer.doc.session === doc.session && viewer.doc.name === doc.name && viewer.doc.from === doc.from)
}

// Where a document goes (issues 724, 769), whichever view or drawer opened it.
// Beside the content where the column holds both (the content keeps 420px, the
// viewer 480px); in the content's place where it does not — the centre band, or
// Ratchet's drawer open beside a desktop window; over the window on a phone.
// Decided by the measured width, not by the band toggle: a narrow window
// squeezes the same way.
export const SIDE_BY_SIDE_PX = 900

export function runDocumentLayout({ open, mobile, width }) {
  if (!open) return null
  if (mobile) return 'screen'
  return width >= SIDE_BY_SIDE_PX ? 'side' : 'in-place'
}
