// Which document the viewer shows, and where (issue 702). A module, not props:
// the strip, a chat turn's attachment card and Ratchet's drawer all open one.
// `place` is 'run' (beside the run view) or 'assistant' (in Ratchet's drawer).
import { reactive } from 'vue'

import { sessionDocumentUrl, sessionUploadUrl } from './api.js'

export const viewer = reactive({ doc: null, place: null })

// A strip row: `{session, name, bytes, changed, version, kind}`.
export function documentEntry(row) {
  return { ...row, url: sessionDocumentUrl(row.session, row.name), from: 'offer' }
}

// A message attachment: `{name, stored, bytes, media_type, session}`. Only one
// that names a file in its session's store can be opened.
export function attachmentEntry(attachment) {
  if (!attachment?.stored || !attachment?.session) return null
  return {
    session: attachment.session,
    name: attachment.name,
    bytes: attachment.bytes,
    changed: null,
    kind: null,
    url: sessionUploadUrl(attachment.session, attachment.stored),
    from: 'attachment',
  }
}

export function openDocument(doc, place) {
  viewer.doc = doc
  viewer.place = place
}

export function closeDocument() {
  viewer.doc = null
  viewer.place = null
}

export function isOpen(doc, place) {
  return Boolean(viewer.doc && doc && viewer.place === place
    && viewer.doc.session === doc.session && viewer.doc.name === doc.name && viewer.doc.from === doc.from)
}

// Where a run's document goes (issue 724). Beside the run where the content
// column holds both (the run keeps 420px, the viewer 480px); in the run view's
// place where it does not — the centre band, or Ratchet's drawer open beside a
// desktop window; over the window on a phone. Decided by the measured width, not
// by the band toggle: a narrow window squeezes the same way.
export const SIDE_BY_SIDE_PX = 900

export function runDocumentLayout({ open, mobile, width }) {
  if (!open) return null
  if (mobile) return 'screen'
  return width >= SIDE_BY_SIDE_PX ? 'side' : 'in-place'
}
