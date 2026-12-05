# Run documents

A run can offer documents to the operator: its spec, plan and goals when it asks
for approval, a report, a diff. The platform shows them in a strip at the top of
the run's view, and the operator opens one in a viewer beside the run (full
screen on a phone). Ratchet's chat has the same strip, and its documents open in
the same viewer. The operator can comment on a document and send the comments to
the run, or to Ratchet, in one batch.

Issues #702, #769 and #770. This page covers what a session does, what the
operator sees, and the safety rules that apply because the files are written by
a worker.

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
- **The viewer** is one, whichever strip or card opened it (#769). It opens
  beside the content on a wide screen (Vuetify's non-mobile breakpoint) when the
  content column holds both: 420px for the content and 480px for the document.
  Where it does not, the document takes the content's place, and closing it gives
  the content back. Narrow places include the centre band, and Ratchet's drawer
  open beside a desktop window (at 1440px with the navigator and the drawer open,
  that leaves the document about 440px). The width is measured, so a narrow window
  and the band behave alike. On a phone it opens over the window with a back
  arrow, above Ratchet's drawer if that is open, and the browser's back gesture
  closes it.
  - It works over any view: a run, the fleet list, the settings views.
  - Its title says where the document came from: "from <run name>" or
    "from Ratchet".
  - Moving to another view or run closes it. Switching Ratchet's project closes a
    document from Ratchet. Closing Ratchet's drawer does not, since the document
    no longer sits inside the drawer.
  - Opening a document marks that version seen.
  - When the strip lists the open document under a newer version, the viewer
    shows the new version by itself and says "updated" in its meta line. With
    comments pending it asks first (see Comments).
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

## Comments

The operator selects text in an offered document, writes a comment, and repeats.
One Send delivers the document's comments to the session that offered it, as one
message (#770). Comments are a way to ask and request changes, not notes:
nothing stays attached to the document once they are sent.

- **Where.** A document from a strip, drawn as text: rendered Markdown, the
  Markdown source view, code and plain text. Images, binary files, files too large
  to draw and chat attachments take no comments.
- **Making one.**
  - Select text in the document: a "Comment" button appears beside the selection.
  - On a touch screen, a tap on a paragraph, list item, table row or other block
    of the rendered view outlines it and shows a "Comment" chip. The chip opens
    the editor for the whole block. Links keep their own taps, and a tap elsewhere
    dismisses the chip.
  - "Comment on document" (the speech-bubble button in the title row) needs no
    selection.
  - The editor saves with Save or Ctrl/Cmd+Enter. Escape cancels it without
    closing the document.
- **Where it sits.** Each comment carries the quoted text, the nearest heading
  and the source lines.
  - In the rendered view the lines come from the block the selection starts and
    ends in. Every rendered block carries its source line range, and inside a code
    block the lines narrow to the selected code.
  - In the source view, code and plain text, the lines are counted exactly.
  - Where no block carries lines (a drawn mermaid chart), the quote is looked up
    in the source. One occurrence gives its lines. Otherwise the comment says
    "lines not resolved" and keeps the quote and heading.
- **Pending.** A pending comment tints its quote, using the CSS Custom
  Highlight API; a browser without it gets a bar beside the block instead. A
  numbered marker at the right edge opens it for editing. A tray at the bottom of
  the viewer lists the pending comments with edit and delete, "Discard all" (asks
  first) and Send. On a phone the tray is a bar ("N comments · Send") that expands
  into the list.
  - The quote is looked for in its drawn text on every render, between the
    start of the block holding its first line and the end of the block holding
    its last line, so a selection across paragraphs is found. The same words
    further on in the document do not count. A comment without lines is looked
    for anywhere.
  - A quote made in the source view, with its markup, counts as still there
    while the source holds it at its lines. It gets a marker without a tint.
  - A quote that is gone, as after the text was rewritten, gets no marker and no
    bar. The comment shows only in the tray.
  - An edit saved after its comment was sent or removed (here, or in another tab)
    keeps the editor open. It says so and offers to save the words as a new
    comment.
- **One batch per document.** Each document has its own pending comments and its
  own Send: read, comment, send, move on.
- **Kept on this device.** Pending comments are kept in the browser's local
  storage under `lmer.documentComments`, per run (by run key) or per Ratchet
  project, and document name. They survive a reload, not a change of device.
  Nothing is stored on the server.
  - **Other tabs:** every change re-reads storage and changes only its own
    document's draft. A `storage` event from another tab updates this tab's
    drafts. So two tabs never overwrite each other's comments, and comments one
    tab sent do not come back from another.
  - **Sending:** removes only the comments it sent. A comment added, or one
    edited, while Send was in flight stays pending. Discarding removes the
    document's draft.
  - **A browser that refuses storage:** it keeps them for the page and says so.
    The changes this tab makes while writes fail are kept in order. Each later
    change replays them over what storage then holds, so the other tabs' changes
    made meanwhile stay, on this document too. When a write succeeds again,
    storage holds both.
- **Who gets them.**
  - A run's comments go to its live session, not to whichever session wrote the
    file.
  - Ratchet's comments go to the Ratchet session running now.
  - A run that stopped on a question has nothing running to read a message, so
    Send reads "Send as the answer to its question" and answers it through the
    answer route. That starts the run again with the comments as the answer.
  - A stopped run that moved to another project needs its project confirmed in
    the answer box first. There, Send is off and says so.
  - With no live session and no waiting question, Send is off and says why.
  - Send is always a message, whatever the document is for. A run waiting on a
    question receives the comments like anything else typed in its chat.
- **What is sent.** Send first saves the batch in the session's upload store
  (the route the chat composer uses for an attached file, as
  `comments-<document>.txt`), then sends one message:

  ```
  Comments on spec.md (2), in document order. Also saved as
  [lmer upload] /home/developer/.lmer-uploads/<stamp>-comments-spec.md.txt (txt, 1 KB)

  ## 1. spec.md · § 2 Approach · lines 41-43

  > the quoted text

  The comment.

  ## 2. spec.md · whole document

  A comment on the whole document.
  ```

  - **Order:** comments with lines by line, then those without, then the
    whole-document ones.
  - **Quotes:** the saved file has them in full, and the message cuts a quote at
    600 characters (code points, so an emoji is never split).
  - **Quoted text is printable.** Line breaks (CR, CRLF, NEL, U+2028, U+2029)
    become new quoted lines. Every other control character but tab is written out
    as `\xNN`, as the bus does. A heading or a file name in a label is one line.
    So nothing in a document can start a line of its own: not in the message, the
    saved file or an answer.
  - **Long batches:** a message is limited to 16,384 characters. A longer batch
    is sent as one line per comment, pointing to the saved file. If even that is
    too long, Send refuses and the comments stay.
  - **The file refused:** with no upload store (409), a file over the size cap
    (413), or a type the platform does not take (415, which includes a comment
    holding control characters), the message goes without the file and says why.
  - **Failures:** any other failure keeps the comments and shows the reason in the
    tray. A retry reuses the file already stored while the batch is unchanged, so
    a failed message leaves at most one copy.
  - **Time tracking:** the message is an ordinary operator message, and an answer
    is an ordinary answer, so both count as activity like any other.
- **Offered again while comments are pending.** Words typed in an open editor
  count as pending too. The viewer keeps the copy the comments were written on
  and says "<name> was offered again since you commented". It offers:
  - **Send as they are:** each comment quotes its own text.
  - **Discard.**
  - **Show the new version:** the comments, and an open editor with its words,
    are kept. Their markers and tints are found again by quote where the text
    still matches.

  Cancelling an open editor with nothing saved lets the waiting version load.

  Opening a document whose pending comments were written for an older version
  shows the same notice.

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
    keeps only highlight.js class names on `<span>` and `<code>`;
  - one more attribute, `data-source-lines`, the block's source line range for
    comments. The same hook keeps it only when its value is two numbers and a
    dash (`12-14`). The chat shapes do not allow it.
  Code is wrapped in one fence longer than any backtick run inside it, so it
  cannot close the fence and continue as markdown. Nothing is evaluated.
- **highlight.js** (BSD-3-Clause, pinned at 11.11.1): core build and the
  languages above, loaded only with the viewer's chunk, nothing from a CDN.
  Colours are the app's own CSS, for light and dark.

Tests: `tests/test_lmer_signal_offer.py`, `tests/test_platform_documents.py`,
`tests/test_platform_transcripts.py` (attachments), the vitest suites
`DocumentRender`, `DocumentStrip`, `DocumentViewer`, `AttachmentCards`,
`AssistantChatDocuments`, `DocumentComments` and `DocumentCommentsView`, and the
document-shape guards in `tests/test_platform_web_markdown.py`. Screenshots come
from `web/tests/browser/run_documents.py` and
`web/tests/browser/document_comments.py`.
