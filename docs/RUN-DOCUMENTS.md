# Run documents

A run can offer documents to the operator: its spec, plan and goals when it asks
for approval, a report, a diff. The platform shows them in a strip at the top of
the run's view, and the operator opens one in a viewer beside the run (full
screen on a phone). Ratchet's chat has the same strip.

Issue #702. This page covers what a session does, what the operator sees, and
the safety rules that apply because the files are written by a worker.

## Offering a document (inside a session)

```bash
lmer-signal offer spec.md plan.md goals.md   # copy each into the strip
lmer-signal offer build/out.txt --as log.txt # under another name
lmer-signal withdraw plan.md                 # take one off the strip
lmer-signal offer --list                     # what this session offers now
```

- **A copy, not a link.** `offer` copies the file into
  `$LMER_UPLOADS_DIR/documents/<name>`: the session's upload store, which is
  already bind-mounted from the host. The operator reads exactly what was
  offered. After changing a file, offer it again. The run's `/work` checkout
  lives inside the container, so a copy is the only way the host can see it.
- **Same name replaces.** The copy goes to a temporary dot-file first and is
  renamed into place, so the platform never reads half a file.
- **Names** are the file's basename, or `--as`, reduced to `[A-Za-z0-9._-]`.
  A name must not start with a dot and has at most 96 characters.
- **Limits:** 8 MiB per document, 64 documents per session. The daemon enforces
  its own bounds as well (see the safety rules), because a session can write the
  folder without the CLI.
- **Never private, by accident.** `offer` refuses a path under `.lmer-private/`.
  This prevents mistakes; it is not a boundary, since a session can always copy
  a file's contents. What the platform enforces is on its side, by name and
  location: it reads only `documents/`, never follows a link, and refuses a file
  with a second hard link (see the safety rules). A session that renames its own
  private folder to `documents/` gets those files listed. That is no more than
  copying them, which it can always do.
- **`withdraw`** deletes this session's copy and always leaves an empty marker in
  `documents/.withdrawn/<name>`. The marker hides the name for the whole run,
  including a copy an earlier session of the run still holds. Offering the name
  again removes the marker.
- **Needs an upload store.** A session started without one is told so, exit 1.
  `offer` and `withdraw` never use the session bus.

Layout constants (folder names, name rule, limits) live in
`src/ask_channel/documents_layout.py`, shared by the CLI and the platform.

## What the operator sees

- **The strip** sits under the run's name and repo, above the attention banner
  and the answer box. Each document is a card: a file-type icon, the name,
  "offered N ago" and an ✕. Newest first.
  - Where the strip has 600px or more, the cards form a grid, two rows tall until
    "show all N". On a phone they are one row you swipe.
  - **Unseen** (never opened, or offered again since you opened it): bold name, a
    dot, "new ·", a tinted border. The heading counts them ("· 3 new").
  - **✕** hides that version from your list without deleting anything. If the run
    offers a changed version, it comes back as unseen. "hidden (N)" lists hidden
    documents with "show again" and "clear".
  - **Clear** is for a document you are done with: that version leaves the strip
    and the hidden list, and only a changed version brings it back (as new).
    "clear all" under the cards clears every document in the strip, hidden ones
    included. Nothing is deleted from the run's store.
  - Seen, hidden and cleared are kept by the platform, so they hold across devices.
  - A run that offers nothing, or whose documents are all hidden or cleared, shows
    no strip at all. A document offered after that brings the strip back.
  - The strip refreshes every 15 s while the page is visible, and on focus.
- **The viewer** opens beside the run on a wide screen (Vuetify's non-mobile
  breakpoint, where the run list is a permanent drawer) when the content column
  holds both: 420px for the run and 480px for the document. Where it does not —
  the centre band, or Ratchet's drawer open beside a desktop window — the
  document takes the run view's place, and closing it gives the run view back.
  The width is measured, so a narrow window and the band behave alike. On a
  phone it opens over the run with a back arrow, and the browser's back gesture
  closes it. In Ratchet's drawer it opens inside the drawer. Opening a document
  marks that version seen.
  - Markdown (`.md`, `.markdown`) is rendered, with a rendered/source switch.
    Raw HTML is never rendered. HTML comments (`<!-- … -->`) are left out of
    the rendered view, so a stamp line does not show; the source view, fences
    and code spans keep them. As in HTML, a comment ends at its first `-->`, so
    a fence inside a comment is hidden too.
  - A ```` ```mermaid ```` block is drawn as a chart in the rendered view; the
    source view keeps the text. The chart is an image of mermaid's SVG (strict
    security level, the app's light or dark theme, a document's `%%{init}%%`
    cannot change the theme or security settings), so nothing in the finished
    chart runs or fetches. While drawing, mermaid loads an image a node names; the
    page's image policy (`img-src 'self' data: blob:` in `index.html`) refuses any
    other origin, so at most a same-origin GET is made. Its copy button copies the chart's source. A chart wider than the pane scrolls sideways in its box. A
    block that does not parse keeps its source with a one-line note. mermaid is
    downloaded the first time a document holds such a block.
  - Code is one highlighted block with line numbers, by extension: py, js/mjs/cjs,
    ts, vue/html/xml/svg, json, yaml/yml, toml/ini/cfg/conf, sh/bash, sql,
    diff/patch, css, go, rs, Dockerfile, md.
  - Other text is shown as text. Images (by their bytes) are shown fitted.
  - Anything else gets a download button and is not rendered.
  - There is no character limit. Text over 2 MiB is not drawn (download it), and
    code over 512 KiB is shown unhighlighted. Images have no viewer limit below
    the 8 MiB document limit.
- **Across a run's sessions.** Answering a question starts a new session, so the
  strip merges `documents/` from every session of the run, newest session first.
  For each name, the newest session that has the file or a withdrawal marker
  decides. A run's sessions are the ones the registry still holds (live and
  crashed) plus every session the projects database bound to the run's key at
  spawn, which is how a session that exited cleanly stays in the merge. A host
  not in projects mode only sees the registry's sessions and the run's latest.
  On a schema-2 work repo, answering a question founds a new execution with its
  own run key rather than a new session of the same run. The documents stay on
  the asking run's view, above its answer box, and the answering execution
  starts with an empty strip of its own.
- **After the session or run ends.** A worker's upload store stays on the host
  beside its transcript, so the strip stays readable on a finished run for as
  long as its logs are kept. Ratchet's store is per host and outlives its
  generations.

## Attachments at their message

A message posted with `lmer-signal post/note/ask --attach` carries its files on
the bus record. The chat now draws them as cards under the message for every
speaker, and a card opens the file in the same viewer. Images show a thumbnail.
A question's attachments appear where the question appears in the conversation.
The answer box and the ask dock do not show them: their data (the run-state
question, the legacy ask folder) records no attachments, and the strip covers
approvals.

Attachments do not appear in the strip. The strip is what the run currently
offers, and attachments belong to their message.

## Routes

Same guard as `GET /api/sessions/{id}/uploads/{name}`.

| Route | What it does |
|---|---|
| `GET /api/sessions/{id}/documents` | The run's strip: `{documents, hidden, hidden_count}`. Each row: `session, name, bytes, changed, version, kind, seen, hidden`. |
| `GET /api/sessions/{id}/documents/{name}` | One document from that session's own store. |
| `POST /api/sessions/{id}/documents/{name}/marks` | `{seen: version}`, `{hidden: version}`, `{hidden: null}` or `{cleared: version}`. A cleared version is in neither `documents` nor `hidden`. |

`version` is `"<size>-<mtime_ns>-<inode>-<ctime_ns>"`. An offer is a rename, so it
gets a new inode, and a session that swaps the content and puts the mtime back
still moves the ctime. A false "changed" only marks the document unseen again. `kind` comes from the extension and picks
the icon only.

## Safety rules

The files are written by a worker through an `rw` mount, so:

- **Listing.** `documents/` is opened by descriptor with
  `O_DIRECTORY|O_NOFOLLOW`; a symlinked folder is not listed. Only regular files
  directly inside it are listed (`lstat`, no following), with names that pass the
  name rule and sizes within the limit. Symlinks, directories, FIFOs, devices,
  dot-files and temporaries are skipped, and so is a file with more than one
  hard link, which is the same file somewhere else, such as under
  `.lmer-private/`. At most 256 entries of one store's folder are read per
  listing, whatever their names, in directory order, and of those the newest 64
  documents are kept. A poll's cost is bounded by that, however many files a
  session writes. A session that floods its own folder can hide its own
  documents this way, and nothing else. A modification time that is out of
  range shows as no time rather than failing the listing.
- **Withdrawals** are looked up by name: for each name an older session
  offers, the platform checks `.withdrawn/<name>` in every newer session's
  store. The `.withdrawn/` folder is never listed, so no number of markers can
  push a withdrawal out.
- **Reading.** The file is opened relative to that descriptor with
  `O_NOFOLLOW|O_NONBLOCK`, checked with `fstat` (a regular file with one link,
  within the size limit), and read from that descriptor.
  A name outside the rule (`..`, anything with `/`, `.lmer-private`) is a 404, and
  so is a file that changed type or vanished after the listing.
- **Type from the bytes, every time.** An image signature is served as that image
  type, `inline`. UTF-8 text with no control characters (the rule
  `lmer_platform.uploads` uses) is served as `text/plain; charset=utf-8`, even
  for `.html` or `.svg`. Everything else is `application/octet-stream`.
  Non-images are `Content-Disposition: attachment`. Every response of the
  document routes, errors and the guard's 401 included, carries
  `X-Content-Type-Options: nosniff`,
  `Content-Security-Policy: sandbox; default-src 'none'` and
  `Cache-Control: no-store`, so opening the raw URL runs nothing either.
- **`.lmer-private/`** is at the store root, outside `documents/`, and its name
  fails the rule, so no path reaches it. A hard link to one of its files is
  refused in the listing and on read. It is never listed, previewed, served or
  counted under its own name or location. The limit is a session that moves its
  own private files into `documents/`, as above.
- **Marks** live beside the store, outside the mount
  (`<store>.documents-marks.json`), written atomically under a lock, so the
  container cannot edit them. Marks for documents no longer offered are dropped
  on the next write.
- **Rendering.** Markdown goes through `Markdown.vue`, still the app's only
  markdown renderer and its only `v-html`, in a document shape:
  - its own parser with `html: false`, images disabled at the parser, links only
    http, https and mailto (new tab, `noopener noreferrer`), no fuzzy links;
  - DOMPurify with the chat's allowlist plus `<span>` and `class`, and a hook that
    keeps only highlight.js class names on `<span>` and `<code>`.
  Code is wrapped in one fence longer than any backtick run inside it, so it
  cannot close the fence and continue as markdown. Nothing is evaluated.
- **highlight.js** (BSD-3-Clause, pinned at 11.11.1): core build and the
  languages above, loaded only with the viewer's chunk, nothing from a CDN.
  Colours are the app's own CSS, for light and dark.

Tests: `tests/test_lmer_signal_offer.py`, `tests/test_platform_documents.py`,
`tests/test_platform_transcripts.py` (attachments), the vitest suites
`DocumentRender`, `DocumentStrip`, `DocumentViewer` and `AttachmentCards`, and the
document-shape guards in `tests/test_platform_web_markdown.py`. Screenshots come
from `web/tests/browser/run_documents.py`.
