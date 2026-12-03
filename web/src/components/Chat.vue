<script setup>
// One run's conversation, read from the harness transcript (spec D6 / §10.4).
//
// The terminal beside this is the faithful view — every byte the session drew.
// This is the readable one, and the two are sourced differently on purpose: a PTY
// stream is a redrawing screen, so "who said what" can only be reconstructed from
// the structured transcript the harness already writes.
//
// The consequence is that the two halves of a conversation have different
// latencies, and that shapes this whole component:
//
//   reading  ← GET  api/sessions/{id}/messages   (append-only history, polled)
//   writing  → POST api/sessions/{id}/input     (the session's control plane)
//
// A message sent through /input does not appear in the transcript until the
// harness writes it, which is after the session's TUI has accepted the keystrokes
// and started a turn — seconds, sometimes longer. So a sent message is held
// locally as *pending* until the poll finds it, and a slow transcript is never
// reported as a failed send. Only the POST failing is a failure.
//
// The chat spans every session of the run, not just this one. Answering a question
// respawns the run in a new container, and the operator should not have to know
// that happened — the server concatenates the sessions it can join (see
// lmer_platform.transcripts for which those are), so this component just renders
// what it is given, in order.
//
// Why there is no composer for a run waiting on you
// -------------------------------------------------
// A question-blocked run has already exited: there is nothing to type into. The
// answer path is a different action — respawn the run with the answer, which the
// fresh session records at its own start — and it belongs to AnswerBox, above this
// view. An input box here would be a control that looks like it works and silently
// goes nowhere, which is the exact failure the /input route is loud about
// avoiding. `composerMode` is the seam that keeps the two apart.
//
// Answers you gave through the ask channel are in here too
// --------------------------------------------------------
// An lmer-ask answer never goes through /input: it is a file the platform writes
// into a directory the session polls, so the harness records nothing about it and
// the transcript genuinely has no trace of the operator's words. The server
// interleaves the channel's questions and answers into this timeline instead
// (lmer_platform.transcripts), and they arrive as ordinary messages — the answer
// with role 'user', so it falls into the verbatim branch below with everything
// else you sent, and `via: 'ask'` only so the header can say where it came from.
// Nothing here has to know about the ask channel beyond that one label.
//
// Why the agent's half is rendered and yours is not
// -------------------------------------------------
// What the agent writes is markdown in practice — fenced commands, lists, tables
// — and shown verbatim it is a wall of asterisks and backticks. What *you* sent
// is shown exactly as sent: it is a message typed into a session, and a bubble
// that quietly ate a pair of asterisks would be misreporting what the run got.
// The split keeps the two sides of the conversation looking different too, which
// is what a thumb-scroll reads before any of the words.
//
// The rendering itself is not this component's: Markdown.vue owns it, for the
// operator channel as much as for here, and its header says why turning
// container output into markup is one implementation rather than three. What
// belongs to this file is the *split* above — which half goes through it.
//
// The three grounds
// -----------------
// operator, live testing: "assistant messages, user messages, assistant actions
// should all be color coded backgrounds". A scroll of this pane is three kinds of
// thing — the agent talking, you talking, and the agent doing — and read as one
// column of prose it takes a header per turn to tell which. So each kind is drawn
// on its own ground: `ground()` below decides which, and the colours are the
// theme's (main.js, both schemes, so the switcher repaints them).
//
// What that buys is one visual identity for "something I sent" however it
// travelled — typed into the composer, merged back from the ask channel, or still
// held as pending — which is what the ask-channel merge was for in the first
// place.
//
// The other kinds of turn take the action ground rather than colours of their
// own: a watch the session armed, firing (`transcripts.MONITOR_ROLE`), or input
// the platform typed (`transcripts.PLATFORM_ROLE`). They are machinery talking,
// which is what that ground already means here, and extra tones would be more to
// tell apart on a phone for turns that are rare.
//
// Who a turn is titled as
// -----------------------
// operator, live testing: "in the agent chats the agent messages are titled as
// `assistant` - they should be `lmer` in run chats and `uber lmer` in the uber
// lmer chat". The transcript's role is a *code* spelling — 'assistant' is the
// module, the taskdef and every API field, and AssistantChat.vue's header states
// the contract that the word reaches an operator nowhere — so a role is never
// rendered. It is mapped, `agentLabel` carries the one name that differs between
// the two places this component is mounted (same reasoning as `composerLabel`),
// and a role this build has never seen falls back to a name rather than to
// itself: a raw role string on the screen is the bug being fixed, and the next
// harness release is free to invent one.

import CopyButton from './CopyButton.vue'
import {
  computed, defineAsyncComponent, nextTick, onBeforeUnmount, onMounted, ref, watch,
} from 'vue'
import { useTheme } from 'vuetify'
import {
  mdiAlertCircleOutline,
  mdiClose,
  mdiCogOutline,
  mdiDraw,
  mdiFileDocumentOutline,
  mdiLockOutline,
  mdiPaperclip,
  mdiRefresh,
  mdiSend,
  mdiUnfoldMoreHorizontal,
} from '@mdi/js'
import {
  fetchAssistantHistory, fetchSessionMessages, sendSessionInput, sessionUploadUrl, uploadSessionFile,
} from '../api.js'
import { ago } from '../format.js'
import { withoutOutboundCopies } from '../outbound.js'
import { inView, layerOf } from '../conversation.js'
import { operatorGround, readDraft, storeDraft } from '../projects.js'
import { chatScrollLongMessages, chatTintOperator } from '../operatorChat.js'
import { composerKeydown, enterHint } from '../composerKeys.js'
import { mergeHistory, olderPage, historyGaps, historyWithoutOutboundCopies } from '../assistantHistory.js'
import { dispatchRunRef, parseRunRef, runKey } from '../runref.js'
import { assistantName } from '../ratchet.js'
// Send Privately (issue 510). Static: too small to earn a chunk of its own, and
// mounted only while open, so its text exists only then.
import PrivateSend from './PrivateSend.vue'
import AttachmentCards from './AttachmentCards.vue'
// The optional sketch phase (issue 246, slice 2). Its own chunk, like the
// renderer and the terminal: it is a canvas and three tools that most sends
// never open, and the fleet view must not pay for it on first paint.
const SketchPad = defineAsyncComponent(() => import('./SketchPad.vue'))

// The renderer arrives as its own chunk, fetched the first time a view renders one
// — Markdown.vue's header has the numbers and the reason (the fleet view is the
// landing screen and shows no markdown at all). Same shape as the terminal's
// split, and nothing is drawn while it is on its way: a placeholder for *this*
// text would be a second render path for it.
//
// What it costs here is one round trip in which every turn has a header and no
// body, which the ref exists to notice — see the watcher at the end of this block.
const rendererLoaded = ref(false)
const Markdown = defineAsyncComponent(async () => {
  const renderer = await import('./Markdown.vue')
  rendererLoaded.value = true
  return renderer.default
})

const props = defineProps({
  workspaceId: { type: String, default: undefined },
  // The color of the project `workspaceId` names, for the operator's ground (issue 646).
  projectColor: { type: String, default: undefined },
  conversationKey: { type: String, default: null },
  // The id, not the session object: the fleet poll replaces that object every ten
  // seconds and a watcher on it would restart a working view for no reason. Same
  // reasoning as Terminal.vue.
  sessionId: { type: String, required: true },
  assistantHistory: { type: Boolean, default: false },
  readOnly: { type: Boolean, default: false },
  sendPaused: { type: Boolean, default: false },
  // Whether the run is stopped waiting for an answer. A run-level fact the fleet
  // view already knows, and the one thing that changes what the composer is for.
  questionPending: { type: Boolean, default: false },
  // Whether a *live* session is waiting on its ask channel (T23). Different from
  // questionPending in the way that matters here: there is still something to
  // type into, so the composer stays — but what it types lands wherever the
  // harness's focus happens to be, which is exactly what the ask channel exists
  // to route around. So the composer is kept and captioned, not removed.
  askPending: { type: Boolean, default: false },
  // What the composer says it is for. A prop rather than the sentence below it,
  // because this component is pointed at two kinds of session: a run's, where
  // "this session" is the run you are already looking at, and the supervisor's in
  // the right-hand drawer, where the whole feature is shaped around never
  // mistaking one for the other (AssistantChat.vue). The label is the last thing
  // read before typing, so it is the last place that can name the recipient.
  composerLabel: { type: String, default: 'say something to this session' },
  // What the agent's own turns are titled. Defaults to the worker's name, which
  // is what a run's chat wants and what every consumer but the drawer passes
  // nothing for; AssistantChat.vue passes the supervisor's. A prop for the same
  // reason `composerLabel` is one — the two conversations must not be tellable
  // apart only by which edge of the screen they are docked to.
  agentLabel: { type: String, default: 'lmer' },
  // Which turns are drawn (issue 488; conversation.js has the partition).
  //   'session'       every spoken turn, the harness's internals behind a button
  //                   — the run chat's rendering, unchanged, and the default.
  //   'conversation'  bus records, private reply copies and required digests.
  //   'transcript'    the conversation with the harness's own turns muted beside
  //                   it — tool calls, watch events, hook re-prompts, unposted
  //                   prose — for debugging a stuck session.
  // The drawer picks between the last two from a platform-side setting
  // (operatorChat.js); RunDetail passes nothing.
  view: {
    type: String,
    default: 'session',
    validator: (value) => ['session', 'conversation', 'transcript'].includes(value),
  },
  // The run's own files, so a filename an agent mentions opens the file it names
  // (issue 616). Only the run view passes this; the drawer's conversation is not a
  // run's, and an empty list renders exactly as before.
  files: { type: Array, default: () => [] },
  now: { type: Number, default: () => Date.now() },
  // The uber lmer pane (issue 575): the card grows to the bottom of its column, and
  // the message count and earlier-messages button are the parent's to draw.
  fill: { type: Boolean, default: false },
})

const emit = defineEmits(['replying'])

// What a turn's role is titled as, for the roles that are not the agent's. See
// the header: the role itself is never shown.
const SPEAKERS = {
  user: 'you',
  monitor: 'the watch fired',
  platform: 'lmer platform',
}

// Everything else: the harness's own 'system' prose today, a role a later release
// invents tomorrow. Named rather than passed through, because a raw role on the
// screen is what this map exists to prevent.
const OTHER_SPEAKER = 'the session'

// How often the transcript is re-read. Slower than the terminal's socket because
// this is polled history, not keystroke echo, and each poll costs the daemon a
// parse of the tail of a file.
const POLL_MS = 5000

// Messages on a cold open, as a tail: a long run's conversation is hundreds of
// turns and the interesting end is the last few.
const INITIAL_TAIL = 40

// What "earlier messages" steps back by each time.
const PAGE = 40

// How long a message the transcript does not have yet is captioned as still going
// out. Not a failure — the send already succeeded — just the honest answer to "did
// that go through?" for the seconds before the harness writes the turn down. What
// happens when it runs out is that the caption stops: the window moves WORDING and
// nothing else, and no clock in this component decides what is held (pendingLabel
// below, and `settlePending` above it).
const PENDING_GRACE_MS = 45000

// How far off the end still counts as "reading the end". About one turn's worth:
// a thumb that has come to rest a few pixels short is still following, while a
// reader who has scrolled back deliberately is not.
const STICK_SLACK_PX = 64

const scroller = ref(null)
// Whether the reader is following the end of the conversation. Remembered rather
// than measured at the moment it is needed, because this pane is a tab panel:
// hiding it destroys its scroll box and showing it again hands back a fresh one
// scrolled to the top, so "where is it scrolled right now" stops answering "is
// this person reading the newest turn".
const following = ref(true)
const messages = ref([])
const sessions = ref([])
const total = ref(0)
const note = ref(null)
const live = ref(false)
const phase = ref('loading')
const problem = ref(null)
const draftKey = props.conversationKey || `session:${props.workspaceId}:${props.sessionId}`
const draft = ref(readDraft(draftKey).text)
watch(draft, text => storeDraft(draftKey, text, []))
const sending = ref(false)
const pending = ref([])
// Ratchet's "talking" mood (issue 581): an operator message is in flight or
// has not yet shown up in the transcript.
watch(() => sending.value || pending.value.length > 0, (value) => emit('replying', value), { immediate: true })
const showInjected = ref(false)
const historyGenerations = ref(new Map())
let predecessorPoll = 0
let historyConversation = null
let earlierLoading = false

// The next `since` to poll with. Server-issued: computing it from a message count
// would skip or repeat the moment one record normalised to nothing.
let cursor = 0
// The transcript turns the bubbles that are already gone took with them, by `seq`.
// Belongs beside `pending` and outlives it — a settled bubble is dropped, so this
// is the only thing left that remembers the turn it settled against. Not a ref:
// nothing renders it. Dropped with `pending` and the cursor in `start()`, and the
// rule it exists for is the last paragraph above `settlePending`.
const consumed = new Set()

// --- files the operator hands this session (issue 246) -----------------------
//
// Three ways in, one tray: a drop on the composer, a paste into it, and the file
// picker — which is also the camera roll on a phone, and the reason the picker is
// not the afterthought it looks like. What they produce is identical, so they all
// end in `stage()`.
//
// The tray is *staged*, not sent: the files go to the daemon when the message
// does, so an operator who attaches something and then thinks better of it has
// shown it to nobody. `send()` uploads first and types second — a message naming
// a file that failed to store would send the agent to a path that is not there.
const attachments = ref([])
let attachmentId = 0
const picker = ref(null)
const dragging = ref(false)

// What the OS file dialog is *hinted* with, and deliberately the widest set lmer
// can ever accept rather than this host's configured list. A superset can only
// offer a file the daemon then refuses — with a sentence naming what it takes,
// which is shown in this pane — while a client-side copy of the allowlist that
// drifted narrow would *hide* an allowed file from the picker, on a phone, with
// nothing to explain why. The daemon is the only place the policy lives
// (lmer_platform.uploads.KNOWN_TYPES); this is a hint, and
// tests/test_platform_web_uploads.py pins it as a superset of that table.
const ACCEPT = [
  'image/png', 'image/jpeg', 'image/gif', 'image/webp',
  'application/pdf', 'text/plain',
].join(',')

// A bound rather than a policy: a folder dropped by accident is hundreds of
// files, and uploading them one request at a time is not what the operator meant.
const MAX_ATTACHMENTS = 5

function stage(files) {
  const arriving = Array.from(files || [])
  if (!arriving.length) return
  const room = MAX_ATTACHMENTS - attachments.value.length
  if (room <= 0) {
    problem.value = `${MAX_ATTACHMENTS} files at a time — send these first`
    return
  }
  if (arriving.length > room) {
    // Said out loud: silently keeping the first few would read as all of them
    // having been attached.
    problem.value = `only the first ${room} of those were attached (${MAX_ATTACHMENTS} at a time)`
  }
  for (const file of arriving.slice(0, room)) {
    attachments.value = [...attachments.value, {
      id: (attachmentId += 1),
      file,
      // The browser's name for it, shown here and sent as a suggestion. What it
      // is stored as is the daemon's answer (it sanitises and timestamps), and
      // what it is *taken* as comes off the bytes — so nothing here is a claim
      // about the file's type.
      name: file.name || 'pasted-file',
      size: file.size,
      // A local preview, so what was attached is visible before anything has
      // been uploaded. Only for images, and only from the file already in the
      // browser — this needs no round trip and no route.
      preview: file.type?.startsWith('image/') ? URL.createObjectURL(file) : null,
    }]
  }
}

// --- the optional sketch phase (issue 246) -----------------------------------
//
// Before sending, an image can be drawn on: highlight an area, point an arrow at
// something. Optional in the strong sense — nothing is re-encoded unless the
// operator accepts a mark, and an attachment nobody marks up is uploaded exactly
// as it was picked.
const marking = ref(null)

const markingFile = computed(
  () => attachments.value.find((item) => item.id === marking.value)?.file || null,
)

function markUp(id) {
  marking.value = id
}

// The marked-up copy takes the original's place in the tray: it is the same
// attachment, with the marks the operator just made. The old preview is revoked
// here because this is the one place a staged file is replaced rather than
// removed, and the browser holds the bitmap alive until it is.
function useMarked(file) {
  attachments.value = attachments.value.map((item) => {
    if (item.id !== marking.value) return item
    if (item.preview) URL.revokeObjectURL(item.preview)
    // `stored` is dropped, not carried: it is a memo about *bytes already
    // uploaded*, and these are different bytes. A send that failed after its
    // upload landed — the case the memo exists for — left one set, and marking
    // the file up then sending again uploaded nothing and named the original,
    // unmarked file. The tray said `…-marked.png`, the send succeeded, and the
    // agent got the image without the marks (!273 review). This is the only
    // place an entry's bytes are replaced; `stage` and `unstage` never move a
    // memo onto a different file.
    const { stored: _replaced, ...rest } = item
    return {
      ...rest,
      file,
      name: file.name,
      size: file.size,
      preview: URL.createObjectURL(file),
    }
  })
  marking.value = null
}

function unstage(id) {
  const going = attachments.value.find((item) => item.id === id)
  if (going?.preview) URL.revokeObjectURL(going.preview)
  attachments.value = attachments.value.filter((item) => item.id !== id)
}

function onPick(event) {
  stage(event.target.files)
  // Cleared so picking the same file twice in a row fires `change` the second
  // time: the input's value is what the event compares against.
  event.target.value = ''
}

function onPaste(event) {
  const files = event.clipboardData?.files
  if (!files?.length) return
  // Only when there are files. A paste of text must stay a paste of text —
  // preventing the default here would break pasting a command into the box.
  event.preventDefault()
  stage(files)
}

function onDrop(event) {
  dragging.value = false
  stage(event.dataTransfer?.files)
}

// Read once, for the upload: the daemon takes base64 in a JSON body, and a data
// URL is what a browser will hand over without a second API. The header before
// the comma is dropped here so the daemon is never sent one.
function base64Of(file) {
  return new Promise((resolve, reject) => {
    const reader = new FileReader()
    reader.onerror = () => reject(new Error(`${file.name || 'that file'} could not be read`))
    reader.onload = () => {
      const text = String(reader.result || '')
      const comma = text.indexOf(',')
      resolve(comma >= 0 ? text.slice(comma + 1) : text)
    }
    reader.readAsDataURL(file)
  })
}

// The previews a bubble carries are object URLs, and they are this component's to
// release: the browser holds the file alive until they are revoked, and a long
// session of pasting screenshots is exactly the case where that adds up.
function release(item) {
  for (const attachment of item.attachments || []) {
    if (attachment.preview) URL.revokeObjectURL(attachment.preview)
  }
}
// What names a bubble, since nothing about one is a name: two identical messages
// are two bubbles, and the transcript has neither of them yet. It is the render key
// and it is what the dismiss below is given — the index was both, and an index
// shifts under a removal, so dropping the first of two bubbles renamed the second
// to the row that had just gone.
let bubbleId = 0
let timer = null
let boxWatcher = null
let disposed = false
// One poll at a time. Two in flight would both read from the same cursor and both
// append what they found, so the conversation would show the overlap twice — and
// there are two ways to get two: a send asks for an immediate refresh, and a slow
// parse of a long transcript can outlast the interval.
let polling = false
// Bumped by every (re)start so a reply from a previous session's request cannot
// land in the list that replaced it.
let generation = 0

// --- an attachment, seen again in the history --------------------------------
//
// A turn read back from the transcript is text, and the file it names is in the
// session's store: this is what turns the one into the other, so an operator
// opening the run on a phone hours later sees the screenshot they sent rather
// than a path. The bubble's own preview (see `release`) covers only the device
// that sent it and only until the page is reloaded.
//
// This is a *prediction*, and a small one deliberately. The daemon composes the
// line, and this end recognises the marker it composed — a contract the caller
// imposes on itself — but what a harness writes into its transcript for a user
// turn is the harness's business. If it rewrites the text there is no match, and
// what is left is the path in full, which is what the agent was given anyway.
// Nothing automated hangs off it: it decides one <img>.
const UPLOAD_REFERENCE = /^\[lmer upload\] (\S+) \(([^,)]+)[,)]/gm

// A turn this pane's operator sent. A peer, Ratchet or a relayed post also reach
// the session as user input; they lean left, and an upload line they quote was
// not attached by this pane. A transcript turn carries no party.
function operatorsOwn(message) {
  return message.role === 'user' && (!message.party || message.party === 'operator')
}

// Only images, and only the ones the daemon said were images when it stored
// them: everything else in a store is a file to open, not a picture to draw.
function uploadsIn(text) {
  const found = []
  for (const [, path, type] of String(text || '').matchAll(UPLOAD_REFERENCE)) {
    if (!type.startsWith('image/')) continue
    // The name, not the path: the read route is scoped to this session's own
    // store and matches the name against what is actually in it, so a path is
    // neither needed nor useful here.
    found.push(path.slice(path.lastIndexOf('/') + 1))
  }
  return found
}

// A thumbnail whose file the store no longer holds — a worker that deleted it
// after copying it into its work dir, an uber lmer incarnation whose entry has
// been rotated away — is dropped rather than drawn as a broken image. The turn's
// text still names it, which is the honest fallback.
const missingUploads = ref(new Set())

function noteMissing(url) {
  // Keyed by the URL rather than the bare name: two sessions of one run can hold
  // files of the same name, and a 404 in one store says nothing about the other.
  missingUploads.value = new Set([...missingUploads.value, url])
}

// Which session's store to ask. A worker's store is per session, while this
// pane's history spans **every session of the run** (`transcripts.read_messages`
// merges them), so resolving every thumbnail against the session the pane is
// pointed at now means a file uploaded before a resume is looked up in the store
// of the session that came after it: 404, no image, and a path into a container
// that no longer exists. Resuming is the ordinary life of a run, so that was the
// ordinary case rather than an edge one (!272 review).
//
// The page already says which transcript each turn was read from (`origin`) and
// which platform session each of those files belongs to (`sessions[].session`),
// so this is read off the payload rather than guessed. The fallback is this
// pane's own session, which is the right answer for a turn that carries no
// origin — one merged in from the ask channel — and for uber lmer, whose store is
// per host and the same whichever incarnation is reading it.
const sessionByOrigin = computed(() => {
  const map = new Map()
  for (const source of sessions.value) {
    if (source.id && source.session) map.set(source.id, source.session)
  }
  return map
})

function uploadUrl(name, message) {
  const owner = message?.session || sessionByOrigin.value.get(message?.origin) || props.sessionId
  return sessionUploadUrl(owner, name)
}

// An older connector's retry blip is served in its place so that positions do
// not move under a polling pane, and is not drawn, internal or not — unless this
// pane drew its other half before the pair closed: then the recovery is drawn
// too, or the pane reads as an outage until it reloads (issue 724).
const served = computed(() => {
  const drawn = new Set(messages.value.filter((message) => !message.blip).map((message) => message.id))
  return messages.value.filter((message) => !message.blip || drawn.has(message.blip_of))
})

const presented = computed(() => {
  let inScope
  if (props.view === 'session') {
    inScope = showInjected.value
      ? served.value
      : served.value.filter((message) => message.kind === 'said')
  } else {
    inScope = served.value.filter((message) => inView(props.view, message))
  }
  const rows = props.assistantHistory ? historyWithoutOutboundCopies(inScope) : withoutOutboundCopies(inScope)
  return rows.map((message) => ({
    ...message,
    // A private send is drawn from `private`: its text is instructions for the agent.
    ...(message.private ? { text: '' } : {}),
    // Only what you sent: these lines are put in a message by this pane, and an
    // agent quoting one back is quoting, not attaching.
    uploads: operatorsOwn(message) && !message.private ? uploadsIn(message.text) : [],
  }))
})

function emptyWrapper(message) {
  return !message.text?.trim() && message.tools?.length > 0 && message.tools.every(
    (tool) => tool.wrapper && !tool.detail && !tool.error && tool.status !== 'failed',
  )
}

const visible = computed(() => presented.value.filter((message) => !emptyWrapper(message)))
const wrappers = computed(() => presented.value.filter(emptyWrapper))

// `total` is what the server counted, blips included; only the undrawn ones
// loaded here can be taken off it.
const shown = computed(() => Math.max(0, total.value - (messages.value.length - served.value.length)))

const hiddenCount = computed(
  () => served.value.length - served.value.filter((m) => m.kind === 'said').length,
)


const canLoadEarlier = computed(
  () => props.assistantHistory
    ? !!olderPage(messages.value, historyGenerations.value)
    : messages.value.length > 0 && messages.value[0].seq > 0,
)

// In fill mode the row can be empty, and an empty row would still keep its margin.
const headerRow = computed(() => !props.fill || phase.value === 'loading'
  || (props.view === 'conversation' && !!transcriptHidden.value)
  || props.view === 'transcript'
  || (props.view === 'session' && !!hiddenCount.value))

const historyHasGap = computed(() => props.assistantHistory
  && historyGaps(messages.value, historyGenerations.value).some((gap) => gap.internal))

// The three states the bottom of the view can be in. Named rather than inlined
// because 'answer' is a pointer at another component, not a composer.
const composerMode = computed(() => {
  if (props.readOnly) return 'closed'
  if (props.sendPaused) return 'send'
  if (props.questionPending) return 'answer'
  return live.value ? 'send' : 'closed'
})

const spansSessions = computed(() => sessions.value.length > 1)

// Which of the three grounds a turn is drawn on. One decision, so a turn cannot
// end up with its header on one colour and its words on another — and one place
// to add a fourth class to, which is why the theme's names are a prefix.
//
// `kind` is asked before `role`, and that order is the whole of it: the harness
// injects turns into the model's context with role 'user' (a system reminder, a
// hook's output), and those are not something the operator sent. They are the
// same machinery as a tool call and they hide behind the same toggle, so they get
// the same ground. Which is a different question from how the words are rendered
// — that one is the role alone, below — because rendering is about not mangling
// bytes and this is about who is speaking.
//
// The agent ground is the *assistant's* rather than "not the operator's", which
// is the part worth stating: a watch firing is neither party, and drawing it as
// the agent talking would attribute an event to the session that only received
// it.
//
// A bus turn says who sent it (`party`), stamped by the server from the
// record's provenance: everything that is not the session reaches it as user
// input, and only the operator's is drawn as the operator's. A transcript turn
// carries no party and is keyed on its role as before.
const PARTY_GROUNDS = {
  operator: 'operator', agent: 'agent', ratchet: 'agent', peer: 'peer', relay: 'relay', platform: 'action',
}

function ground(message) {
  if (message.kind !== 'said') return 'action'
  if (PARTY_GROUNDS[message.party]) return PARTY_GROUNDS[message.party]
  if (message.role === 'user') return 'operator'
  return message.role === 'assistant' ? 'agent' : 'action'
}

// The side a turn sits on: `turn-user` leans right, and only the operator's turns
// may carry it.
function side(message) {
  return message.role === 'user' && !operatorsOwn(message) ? 'inbound' : message.role
}

// The operator's ground in this project's hue (issue 646), checked against the ink
// this theme actually draws on it: full-emphasis body text and the dimmer header.
const theme = useTheme()
const operatorStyle = computed(() => {
  if (!chatTintOperator.value || !props.projectColor || !props.workspaceId || props.workspaceId === 'general') {
    return undefined
  }
  const tinted = operatorGround(props.projectColor, themeInk())
  return { '--chat-operator-ground': tinted }
})

function themeInk() {
  const current = theme.current.value
  return {
    dark: current.dark,
    ink: current.colors['on-surface'],
    emphasis: [current.variables['high-emphasis-opacity'], current.variables['medium-emphasis-opacity']]
      .map(Number).filter((alpha) => alpha > 0 && alpha <= 1),
  }
}

// Another project's assistant on the sending project's hue, under the same
// switch and contrast walk as the operator's own; the fixed peer ground otherwise.
// Memoised: the contrast walk is up to a hundred steps, and this runs per turn
// per render.
const peerGrounds = new Map()
function peerStyle(message) {
  const color = message.peer?.project_color
  if (message.party !== 'peer' || !chatTintOperator.value || !color) return undefined
  const ink = themeInk()
  const key = JSON.stringify([color, ink])
  if (!peerGrounds.has(key)) peerGrounds.set(key, operatorGround(color, ink))
  return { '--chat-peer-ground': peerGrounds.get(key) }
}

// A private file goes when its session does, so an entry from a session that has
// ended names that; nothing records the deletion itself.
function privateRemoved(message) {
  return !live.value || (!!message.session && message.session !== props.sessionId)
}

// What the conversation view is not drawing, so a header counting more turns
// than the list holds is explained on the spot: "why did I not see that" was
// the question behind issue 481, and the answer has to be on the screen.
// Counted as the transcript view would draw them — after the outbound tool
// copies and the empty wrappers are gone — so the number is what the switch
// reveals, not what the route served.
const transcriptHidden = computed(
  () => withoutOutboundCopies(messages.value).filter(
    (message) => layerOf(message) === 'transcript' && !emptyWrapper(message),
  ).length,
)

// The transcript view's muting: the harness's own turns, drawn beside the
// conversation and never as speech. A class on top of the ground, not a fourth
// ground — the three grounds still say who a turn is from; this says it was
// not addressed to the reader.
function muted(message) {
  return props.view === 'transcript' && layerOf(message) === 'transcript'
}

// How a bus channel reads in a header (issue 407); anything unlisted is already
// a word. The assistant's channel carries the configured display name (issue 581).
function sourceLabel(source) {
  const name = source.channel === 'uber-lmer' ? assistantName.value : source.channel
  return source.author ? `${name} · ${source.author}` : name
}

// The one href in this component whose value the container chooses. The daemon
// already drops a `meta.thread` that is not a thread permalink
// (`transcripts._thread_link`); this is the last hop saying so too, because a
// scheme check is one line and the caption stays honest either way — the marker
// still renders, as plain text, for anything that gets past the first.
function threadLink(message) {
  const value = message.thread
  if (typeof value !== 'string') return null
  try {
    return new URL(value).protocol === 'https:' ? value : null
  } catch {
    return null
  }
}

// Several people in several channels share one conversation now (issue 407), so
// a bus turn says who spoke and from where instead of the flat "you" — except
// the operator's own channel, which is still "you". An agent record keeps the
// agent's label; its kind is a chip in the header, not a speaker.
function speaker(message) {
  // A slash command is drawn as machinery but still says who sent it.
  if (message.digest || (message.party === 'platform' && message.comms_kind !== 'command')) {
    return SPEAKERS.platform
  }
  if (message.party === 'peer') {
    const project = message.peer?.project_name || message.source?.author
    return project ? `from ${assistantName.value} · ${project}` : `from ${assistantName.value}`
  }
  const source = message.source
  if (source && source.channel && source.channel !== 'agent') {
    if (source.channel === 'platform' && source.author === 'operator') {
      return SPEAKERS.user
    }
    return sourceLabel(source)
  }
  if (message.role === 'assistant') return props.agentLabel
  return SPEAKERS[message.role] || OTHER_SPEAKER
}

// A digest is the platform's record of something a run did (issue 507): drawn
// as one line naming the run, with the full text on demand.
function digestRef(message) {
  const run = message.digest?.run
  return run ? parseRunRef(`lmer://run/${runKey(run)}`) : null
}

function digestPreview(message) {
  const run = message.digest?.run
  let text = String(message.text || '')
  // The digest text leads with the slug-spelled ref even when the link keys by uid.
  const prefix = run ? `${runKey({ ...run, uid: undefined })} ` : null
  if (prefix && text.startsWith(prefix)) text = text.slice(prefix.length)
  return text.split('\n', 1)[0]
}

const openDigests = ref(new Set())

function toggleDigest(message) {
  const next = new Set(openDigests.value)
  if (!next.delete(message.id)) next.add(message.id)
  openDigests.value = next
}

// A message is served whole up to the server's prose ceiling (issue 724), so a
// spec posted into the chat arrives with its opening. Past this many characters
// it is drawn as its opening, cut at a line, with a control that shows the rest
// in place: the page stays light to render and the reader keeps their place.
const LONG_CHARS = 6000
const openLong = ref(new Set())

// A watch firing is drawn whole on its own line, so it never collapses.
function isLong(message) {
  return message.role !== 'monitor' && (message.text?.length || 0) > LONG_CHARS
}

function opening(message) {
  if (!isLong(message) || openLong.value.has(message.id)) return message.text
  const line = message.text.lastIndexOf('\n', LONG_CHARS)
  return message.text.slice(0, line > LONG_CHARS / 2 ? line : LONG_CHARS)
}

function toggleLong(message) {
  const next = new Set(openLong.value)
  if (!next.delete(message.id)) next.add(message.id)
  openLong.value = next
}

function stale(mine) {
  return disposed || mine !== generation
}

function atBottom() {
  const box = scroller.value
  if (!box) return true
  return box.scrollHeight - box.scrollTop - box.clientHeight <= STICK_SLACK_PX
}

function stickToBottom() {
  const box = scroller.value
  if (box) box.scrollTop = box.scrollHeight
}

// The only thing that decides whether this view is following: the reader's own
// scrolling. Scrolling back up says stop, scrolling to the end says resume.
function onScroll() {
  following.value = atBottom()
}

// Neither side of the text match is the bytes that were typed, so the comparison
// is on whitespace-collapsed text: every run of whitespace — newlines, tabs, a
// no-break space a keyboard or a terminal substituted — becomes one space, and the
// ends are trimmed. What a turn goes through before it comes back is the harness's
// own recording and then the server's normalisation, which joins a turn recorded
// as several text blocks with a blank line between them (lmer_platform.transcripts),
// and trimming only ever touched the ends.
//
// Lossy in whitespace and in nothing else, which is the property that matters:
// two messages whose *words* differ cannot collapse to one string, so the double
// "yes" the seq guard below exists for stays two distinguishable messages.
function comparable(text) {
  return String(text || '').replace(/\s+/g, ' ').trim()
}

// A sent message is matched to the transcript by its text: the harness assigns no
// id we could correlate on, and the alternative — trusting a timeout — would drop
// the pending bubble while the message was still on its way.
//
// One thing settles a bubble, and it is a positive one: the transcript came back
// holding this message. Nothing else takes it off the screen — not the grace window
// running out, not a later turn, not a reply the agent produced in the meantime. A
// message this pane accepted is ASSUMED delivered and this view owns its place in
// the conversation until the transcript agrees, which is the operator's explicit
// decision in issue 254 and is worth stating as a decision rather than as mechanics:
// message loss is exceedingly rare, and a view that quietly removes what somebody
// typed is worse than one that shows it twice.
//
// It replaced a second, negative way out that this rule used to have — an arrival
// backstop, which dropped a bubble once the transcript held ANY operator turn past
// this send's cursor with a reply after it. Neither of those facts is about this
// message, and the hot path was the ordinary one: a message typed at a session that
// is still working is queued and unwritten for as long as the current turn runs
// (Claude Code records such a turn with a prompt source of its own), so a stranger's
// turn plus any reply removed the bubble while the message had not been written down
// yet — and a settled item is dropped, never re-added. The operator's words then left
// the screen having never appeared in the history they were sent into. That is what
// issue 254 reports as messages "in between turns" going missing, and it is why the
// backstop is gone rather than narrowed: no client-side rule can tell a stranger's
// turn from evidence of its own.
//
// What that costs is real and was accepted with the decision. The words are not
// always recoverable: the same server chokepoint that normalises a turn also masks
// credential shapes, deletes the harness's wrapper tags out of the middle of an
// operator turn, and keeps only the tail of a turn past its length cap
// (lmer_platform.transcripts) — each of which leaves a transcript copy that says
// something different from what was sent, and no text rule can match those without
// also matching messages that really are different. A bubble whose copy came back
// rewritten therefore stays up for the rest of the run, beside the transcript's own
// version of it. That is the T121 report (a sent message stuck at the tail of the
// conversation, the agent having plainly acted on it) returning in the one shape it
// still can, and it is the side of the trade the issue chose: the same message
// twice, rather than nowhere. Issue 238 is the other half of it and is a server-side
// story — it closes the transcript gap where a message can be correlated instead of
// guessed at, which is the only place the guessing can actually end.
//
// One rewriting is not on that list, because it is the one this end can undo exactly:
// the platform may have DEFUSED this very message on the way in. A chat message whose
// first character is `!` reaches Claude Code's input box as that TUI's bash escape, so
// the supervisor gives the first column to a `.` and types ". !206 was merged" (issue
// 254, `_sanitize_user_chat`). The prefix is then part of the recorded turn, and it is
// meant to be — nothing here hides it; this only stops the bubble from surviving its
// own delivery. So a pending item whose text starts with `!` accepts two forms as its
// turn: its words, and the defused rendering of those same words. The client does not
// know which harness is on the other side and does not need to — the flag it sends
// asserts only that a person typed this, and on a harness with no such escape the
// second form simply never appears in a transcript.
//
// It has to be spelled out because the whitespace collapse above does not do it. The
// space this defusal used to be collapsed away, so a defused copy matched its bubble
// by itself and nothing here knew the mechanic existed; a `.` does not collapse, and
// without this every message an operator opens with `!` would show twice — bubble plus
// dotted transcript copy — for the rest of the run. Kept as narrow as the reason for
// it: only an item starting with `!`, only the exact defused form of that item's own
// text, and it takes a turn through the same one-consume walk as the plain form, so a
// dotted turn is claimed by the one bubble whose defusal it is and by no other.
//
// Only messages that arrived *after* the send count. Without that, answering "yes"
// twice in one conversation would settle the second bubble against the first
// answer and stop showing that the new one is still in flight. `since` is the
// client's cursor as of the send (see `send()` on why it is read before the round
// trip), which trails the server's end by up to a poll, so the bound forgives that
// lag rather than reaching back past it.
//
// `consumed` separates the same pair from the other side: two sends inside one poll
// interval share a cursor, so the seq guard cannot tell them apart at all, and
// without it one recorded "yes" matched both bubbles and the second message vanished
// while it was still in flight. So the pairing is on order as well as text — a turn
// is taken by at most one bubble, and the oldest unmatched bubble takes it, which is
// the walk itself rather than a sort: `pending` is in send order and `filter` visits
// it in that order. Two identical messages need two recorded turns to clear, in the
// order they were sent, and the second is held until its own turn lands.
//
// Which is why that memory is the component's rather than this call's, and it is the
// whole of what makes the sentence above true. This runs on every absorb — a poll
// that came back with nothing included — and a settled bubble is dropped, so nothing
// else in the view remembers the turn it took. Kept per call, the set was empty again
// on the next pass, the one recorded "yes" looked unclaimed, and the second bubble
// settled against the first one's turn a few seconds after the first: the same drop
// this rule exists to prevent, arriving one poll late and invisible to any fixture
// that settles once.
//
// It keys on `seq` because that is what still names a *position* here — the
// prepend dedupe and the cursor. The server renumbers the whole merged
// conversation on every read, but deterministically from the same history, and
// nothing here rewrites the seq of a turn already absorbed, so the numbers a
// settled bubble left behind go on naming the turns they matched. What they do
// not survive is history renumbering underneath a live view (a transcript file
// that appeared late, or an answer merged in behind the end —
// lmer_platform.transcripts bounds both): the turns already rendered keep the
// numbering they arrived with while a later page carries a new one, so one seq
// can name two of them. That is the same positional reasoning the append dedupe
// above stopped relying on, and removing it from the rest of the read path is
// issue 419. `start()` drops all of them together — a different session behind
// the view is a different numbering, and none of this one's turns may be
// remembered against it.
function settlePending() {
  if (!pending.value.length) return
  const said = messages.value.filter(
    (message) => message.role === 'user' && message.kind === 'said' && !message.blip,
  )
  pending.value = pending.value.filter((item) => {
    const words = comparable(item.text)
    // The same message as the supervisor would have typed it, or nothing to match
    // when this message was never a command to begin with (see above).
    const defused = words.startsWith('!') ? comparable(`. ${item.text}`) : null
    const own = said.find(
      (message) => message.seq >= item.since
        && (!item.history || message.session === item.session)
        && !consumed.has(item.history ? message.id : message.seq)
        && (comparable(message.text) === words
          || comparable(message.text) === defused),
    )
    if (own) {
      consumed.add(item.history ? own.id : own.seq)
      release(item)
    }
    return !own
  })
}

function absorb(page, mode = 'append') {
  // Follow the end only when the end is what is being read. A poll every five
  // seconds that yanks the view down is what makes reading back through a long
  // conversation impossible on a phone — and 'prepend' is that read, so it never
  // follows. A fresh list is scrolled down because its tail is the interesting
  // part, which is why it was asked for as a tail.
  const follow = mode === 'replace' || (['append', 'reconcile'].includes(mode) && following.value)
  const arriving = page.messages || []
  if (mode === 'replace' || mode === 'reconcile') {
    messages.value = arriving
    cursor = page.cursor
  } else if (mode === 'prepend') {
    // Older messages, so the cursor — which tracks the *end* — is untouched. Keyed
    // on the same `id` as the forward read below, and for the same reason: this
    // page deliberately overlaps what is rendered, and a `seq` filter compares a
    // number the page was just renumbered under against the one a held turn
    // arrived with. When they disagree the overlap is drawn twice — under one
    // render key, since the row is keyed by `id`.
    const known = new Set(messages.value.map((message) => message.id))
    messages.value = [
      ...arriving.filter((message) => !message.id || !known.has(message.id)),
      ...messages.value,
    ]
  } else {
    // By `id`, not by `seq`: `seq` is a position in the merged conversation and
    // every read renumbers it, so a transcript row written late lands below the
    // served cursor, shifts every turn after it up one, and the poll hands back a
    // record already on screen — two identical bubbles, same time, same chip
    // (issue 407, operator screenshot 2026-09-05). The id the server now puts on
    // every turn does not move, so the turn is recognised wherever it lands.
    //
    // This drops a redelivered turn and nothing more. The pane still appends to a
    // window it reads by position, so a turn the server stopped serving is not
    // withdrawn, one that changed is not replaced where it stands, and — the case
    // that is a skip rather than a duplicate — the turn whose arrival caused the
    // renumber is below the cursor by the time the cursor moves, so no forward
    // read offers it again. All three need a read path that does not reason about
    // positions at all, which is issue 419; docs/COMMS.md §4 names them.
    if (arriving.length) {
      const known = new Set(messages.value.map((message) => message.id))
      // A turn with no id at all cannot be recognised, so it is kept rather than
      // guessed at. The route names every turn it serves, so this is reachable
      // only from a daemon older than the bundle talking to it.
      const fresh = arriving.filter((message) => !message.id || !known.has(message.id))
      if (fresh.length) messages.value = [...messages.value, ...fresh]
    }
    // Taken even from an empty page: it is the server's answer about where the end
    // is, and history can be renumbered by a transcript file that appeared late.
    cursor = page.cursor
  }
  // What the end looks like is the end's to say. An older page describes it as it
  // was when that page was asked for, and a poll may have moved past that since —
  // a session that exited while the page was in flight came back live.
  if (mode !== 'prepend') {
    total.value = page.total
    sessions.value = page.sessions || []
    note.value = page.note || null
    live.value = !!page.live
  }
  settlePending()
  if (follow) nextTick(stickToBottom)
}

// `older`: a `before` page. Its `total` was read when it was requested and can
// predate what polling has since seen, so it must not move the tail cursor — nor
// say whether the session is live, for the same reason.
function absorbHistory(page, { older = false } = {}) {
  const conversation = page.history?.conversation
  if (historyConversation && conversation !== historyConversation) {
    messages.value = []
    historyGenerations.value = new Map()
  }
  historyConversation = conversation
  messages.value = mergeHistory(messages.value, page)
  const previous = historyGenerations.value.get(page.session)
  historyGenerations.value = new Map(historyGenerations.value).set(page.session, {
    ...page.history,
    cursor: older && previous
      ? previous.cursor
      : Math.min(page.total, Math.max(previous?.cursor || 0, page.cursor)),
  })
  const sources = new Map(sessions.value.map((source) => [`${source.session}:${source.id}`, source]))
  for (const source of page.sessions || []) sources.set(`${source.session}:${source.id}`, source)
  sessions.value = [...sources.values()]
  if (page.session === props.sessionId) {
    cursor = historyGenerations.value.get(page.session).cursor
    if (!older) {
      live.value = !!page.live
      note.value = page.note || null
    }
  }
  total.value = messages.value.length
  settlePending()
  if (following.value) nextTick(stickToBottom)
}

async function loadRecentHistory(mine) {
  const page = await fetchAssistantHistory(props.sessionId, {
    since: -INITIAL_TAIL, limit: INITIAL_TAIL, view: props.view,
  })
  if (stale(mine)) return
  absorbHistory(page)
  for (let count = 1; count < 8 && messages.value.length < INITIAL_TAIL; count += 1) {
    const request = olderPage(messages.value, historyGenerations.value)
    if (!request) break
    const remaining = INITIAL_TAIL - messages.value.length
    const previous = await fetchAssistantHistory(request.session, {
      ...request, since: -remaining, limit: remaining, view: props.view,
    })
    if (stale(mine)) return
    absorbHistory(previous, { older: !!request.before })
  }
}

async function poll() {
  // Not while `start()` is still reading the tail. The cursor is 0 until that
  // read lands, so a poll now reads from the head of the conversation rather than
  // its end, and the tail landing after it would rewind whatever it had advanced.
  if (polling || phase.value === 'loading') return
  const mine = generation
  polling = true
  try {
    if (props.assistantHistory) {
      const page = await fetchAssistantHistory(props.sessionId, {
        since: Math.max(0, cursor - PAGE), limit: 500, view: props.view,
      })
      if (stale(mine)) return
      absorbHistory(page)
      const predecessors = [...historyGenerations.value].filter(([session]) => session !== props.sessionId)
      if (predecessors.length) {
        const [session, history] = predecessors[predecessorPoll % predecessors.length]
        predecessorPoll += 1
        const previous = await fetchAssistantHistory(session, {
          since: Math.max(0, history.cursor - PAGE), limit: 500, view: props.view,
        })
        if (stale(mine)) return
        absorbHistory(previous)
      }
      problem.value = null
      return
    }
    if (props.view !== 'session') {
      await refreshConversation(mine)
      return
    }
    const page = await fetchSessionMessages(props.sessionId, {
      since: cursor,
      limit: PAGE,
    })
    if (stale(mine)) return
    absorb(page)
    problem.value = null
  } catch (exc) {
    if (stale(mine)) return
    // A poll that fails leaves the messages already rendered in place: this view
    // is history, and losing it because one request failed would be worse than a
    // stale list with a line saying so.
    problem.value = exc.message
  } finally {
    polling = false
  }
}

async function refreshConversation(mine) {
  // Re-read the loaded window: a late post can replace prose below the cursor.
  const firstId = messages.value[0]?.id
  let since = messages.value[0]?.seq || 0
  let page = await fetchSessionMessages(props.sessionId, { since, limit: 500 })
  const end = page.total
  const rows = [...(page.messages || [])]
  while (page.cursor < end && page.cursor > since) {
    if (stale(mine)) return
    since = page.cursor
    page = await fetchSessionMessages(props.sessionId, { since, limit: 500 })
    rows.push(...(page.messages || []))
  }
  if (stale(mine)) return
  if (messages.value[0]?.id !== firstId) return
  absorb({ ...page, messages: rows }, 'reconcile')
  problem.value = null
}

async function start() {
  generation += 1
  const mine = generation
  phase.value = 'loading'
  problem.value = null
  if (!props.assistantHistory) messages.value = []
  // Cleared here as well as in `send`'s `finally`, which is guarded by
  // `stale(mine)`: a send in flight when the view switches session leaves that
  // guard true forever, and the composer is `:disabled="sending"` — so the box
  // was greyed out for the rest of the page's life with nothing shown (!272
  // review). The window used to be one POST and is now up to five uploads.
  sending.value = false
  pending.value.forEach(release)
  pending.value = []
  // A different session is a different upload store, so which names came back
  // 404 says nothing about this one's.
  missingUploads.value = new Set()
  // Keep the operator's draft and attachments through rotation. `send` uploads
  // staged files to their eventual target session before referring to them.
  following.value = true
  cursor = 0
  // With the numbering they were recorded against: the turns of the session this
  // view is leaving say nothing about the one it is opening, and a seq held past
  // the reset would hold a new bubble against a turn that is not its own.
  consumed.clear()
  try {
    if (props.assistantHistory) {
      await loadRecentHistory(mine)
      if (!stale(mine)) phase.value = 'ready'
      return
    }
    const page = await fetchSessionMessages(props.sessionId, {
      since: -INITIAL_TAIL,
      limit: INITIAL_TAIL,
    })
    if (stale(mine)) return
    absorb(page, 'replace')
    phase.value = 'ready'
  } catch (exc) {
    if (stale(mine)) return
    phase.value = 'failed'
    problem.value = exc.message
  }
}

async function loadEarlier() {
  // Asking for older turns is the plainest possible statement that the end is not
  // what is being read; prepending leaves the scroll position where it was, which
  // on its own still counts as at the bottom of a short list.
  following.value = false
  const mine = generation
  if (props.assistantHistory) {
    if (earlierLoading) return
    const request = olderPage(messages.value, historyGenerations.value)
    if (!request) return
    earlierLoading = true
    try {
      const page = await fetchAssistantHistory(request.session, { ...request, limit: PAGE, view: props.view })
      if (!stale(mine)) absorbHistory(page, { older: !!request.before })
    } catch (exc) {
      if (!stale(mine)) problem.value = exc.message
    } finally {
      earlierLoading = false
    }
    return
  }
  const first = messages.value.length ? messages.value[0].seq : 0
  const since = Math.max(0, first - PAGE)
  try {
    const page = await fetchSessionMessages(props.sessionId, {
      since,
      limit: first - since || PAGE,
    })
    if (stale(mine)) return
    absorb(page, 'prepend')
  } catch (exc) {
    if (stale(mine)) return
    problem.value = exc.message
  }
}

const privateOpen = ref(false)
const privateButton = ref(null)
const privateNotice = ref(null)

// The dialog has no activator, so focus goes back to the button by hand.
function privateClosed(reason) {
  privateOpen.value = false
  if (reason) privateNotice.value = reason
  nextTick(() => privateButton.value?.$el?.focus())
}

function privateSent() {
  following.value = true
  nextTick(stickToBottom)
  poll()
}

async function send() {
  if (props.readOnly || props.sendPaused) return
  const typed = draft.value.trim()
  // A snapshot of the ids, not a handle on the array. `attachments.value` is
  // replaced (never mutated) by `unstage` and `stage`, so capturing the array
  // meant a file removed mid-send was uploaded and named anyway — the tray had
  // told the operator they pulled it back — while a file dropped mid-send was
  // thrown away unsent by the unconditional clear at the end (!272 review). The
  // tray's controls are disabled while `sending` is true, so the first is now
  // also unreachable; this is what makes the second correct.
  const staged = [...attachments.value]
  const sent = new Set(staged.map((item) => item.id))
  if ((!typed && !staged.length) || sending.value) return
  const mine = generation
  // The session this send is *about*, read once, before anything is awaited.
  // `props.sessionId` was read three times across two round trips — to upload to,
  // to label the memo with, and to type at — and a prop can change in between
  // (`watch(() => props.sessionId, () => start())` exists because it does). With
  // the turnover landing inside the upload window, the bytes went to run A and
  // the memo was stamped `run B`: an aborted send left a memo asserting an upload
  // that never happened in that session, and the next send believed it (!272
  // review round 3). One read is what makes the call and the label the same
  // fact; the `stale(mine)` guards below are what stop this send from *typing*
  // at a session the operator has left.
  const target = props.sessionId
  const workspaceId = props.workspaceId
  // Where the transcript ended when the message went, read BEFORE the round trip.
  // The poll keeps running while the POST is in flight and the harness writes the
  // turn down as soon as the TUI takes the submit, so a poll can absorb this very
  // message and move `cursor` past it first. Read after the await, `since` then
  // points beyond the turn it exists to find and the match may not look behind it,
  // so the bubble outlives its own delivery (issue 237) — and since the text match
  // is now the only thing that ever settles one, it would outlive it for the rest
  // of the run, leaving the operator's message on the screen twice.
  const since = cursor
  sending.value = true
  problem.value = null
  try {
    // The files first, and every one of them, before a single byte is typed at
    // the session: the message names the paths they were stored at, so a message
    // that went while an upload had failed would send the agent looking for a
    // file that is not there. A failure here throws to the handler below with the
    // draft and the tray untouched — nothing was sent, and the operator can try
    // again or drop the attachment.
    const references = []
    for (const item of staged) {
      // Uploaded once **per session**. A send that fails part-way — the second
      // file refused 415, say — leaves the first on the host with no message
      // naming it, and the tray keeps both; without the memo, sending again
      // stored the first a second time under a new name, so one screenshot
      // became two copies of itself in a directory the agent is told to organise
      // (!272 review round 1).
      //
      // Keyed to the session, because the tray survives a session switch the way
      // the draft does and an upload does not: a store is per session, so a memo
      // made in run A skipped the upload in run B and handed B's agent
      // `~/.lmer-uploads/shot.png` — a path that exists in A's container and not
      // in its own, and reads as perfectly correct because the container path is
      // the same in both (!272 review round 2). Re-uploading is exactly what the
      // upload-before-typing order exists for: a message may only name a file
      // *this* session has been sent.
      if (item.stored?.session !== target) {
        const reply = await uploadSessionFile(target, {
          name: item.name, data: await base64Of(item.file), workspaceId,
        })
        // The daemon's own wording, kept verbatim beside the session it belongs
        // to — `target`, the same value the call above used. It composes the line
        // so this end and the transcript-reading end cannot spell it differently.
        item.stored = { session: target, reference: reply.reference }
      }
      if (stale(mine)) return
      references.push(item.stored.reference)
    }
    const text = [...references, typed].filter(Boolean).join('\n\n')
    // `sanitize` because this is a composer: a person typed these words at a
    // session, meaning them as words. That is all this end asserts — the message
    // is not touched here, and what the harness's TUI would otherwise do with it
    // (run a leading `!` as a shell command, issue 254) is decided by the supervisor,
    // which is the only end that knows which harness is on the other side.
    const reply = await sendSessionInput(target, text, { sanitize: true, workspaceId })
    if (stale(mine)) return
    // Held until the transcript catches up. The send has already succeeded, so
    // this bubble is not a maybe — it is "delivered, not yet written down".
    // `since` is where the transcript ended when it went, which is what makes the
    // match forward-looking.
    //
    // `submitConfirmed` records what the route said about the Enter it typed: it
    // answers `submit_confirmed: false` plus a note whenever it could not observe
    // the submit landing (issue 194), which is every message typed at a TUI today.
    // No caption reads it any more — issue 254 settled that a send this pane
    // accepted is assumed delivered — and it is kept because this reply is the only
    // place the view is ever told, and a fact already in hand costs nothing to carry
    // while re-deriving it would cost a round trip. Anything other than an explicit
    // `true` is not a confirmation: a daemon that says nothing about the submit has
    // not confirmed one.
    pending.value = [...pending.value, {
      id: (bubbleId += 1),
      text,
      at: Date.now(),
      since,
      session: target,
      history: props.assistantHistory,
      submitConfirmed: reply?.submit_confirmed === true,
      // Carried so the bubble shows what was attached rather than only the path
      // line, in the seconds before the transcript catches up. The previews are
      // the local ones the tray already had; `release()` revokes them when the
      // bubble goes.
      attachments: staged.map(
        (item) => ({ name: item.name, preview: item.preview }),
      ),
    }]
    draft.value = ''
    // Exactly the ids that went, not the whole tray: a file dropped or pasted
    // while the upload loop was running has not been sent, and clearing it here
    // would discard it silently. Nothing is revoked — the previews of what *was*
    // sent now belong to the bubble above.
    attachments.value = attachments.value.filter((item) => !sent.has(item.id))
    // Unconditionally, unlike a poll: this turn is one the operator just typed,
    // and not showing it would read as the send having gone nowhere.
    following.value = true
    nextTick(stickToBottom)
    // The transcript will not have it yet, but the round trip is cheap and it
    // makes the common case (a session that answers fast) feel immediate.
    poll()
  } catch (exc) {
    if (stale(mine)) return
    // Loud, and only here: the control plane refusing the input is the one thing
    // that means the message was never submitted. Not quite the same as "the
    // session saw none of it" — a write that fails part-way through the payload
    // (the child exiting mid-write) leaves the front of the message typed in the
    // box, and the supervisor's message says how many bytes landed, which is why
    // the server's own words are kept rather than replaced with a flat sentence.
    // Nothing was *sent* either way: the submit CR is the payload's last byte.
    problem.value = `not sent — ${exc.message}`
  } finally {
    if (!stale(mine)) sending.value = false
  }
}

// What is held is decided by the transcript alone (`settlePending`); this is the
// only thing a clock touches, and all it moves is the wording. Two rungs: a send
// that just went says so, because "did that go through?" is a real question in the
// seconds before the harness writes the turn down; past the grace window it says
// nothing, and the bubble is drawn like any other message the operator sent — which
// is what issue 254 decided it is. The empty string is a rung rather than a gap, and
// the header treats it as one: it drops the separator with the caption, so the line
// reads "you" like the transcript's own copy of the message will.
//
// There is deliberately no third rung. The one that was here warned, past the grace
// window, that the session might never have read the message — true of *every*
// message this pane sends, because the supervisor types a submit CR at a TUI and
// cannot observe it landing (issue 194), and therefore printed beside messages that
// had plainly arrived and been answered. A caption that fires on the ordinary case
// teaches an operator to read past it, and the rare real case is visible in the
// terminal view beside this one either way. `submitConfirmed` is still recorded on
// the item (see `send()`); nothing here captions on it.
function pendingLabel(item) {
  return props.now - item.at <= PENDING_GRACE_MS ? 'sending…' : ''
}

// The only way a bubble leaves this pane that the transcript did not decide — and
// it is a tap, not a rule. The operator asked for it after two goes at the cause
// (issue 237 fixed one, issue 238's transcript gap is still open): a message the
// transcript never caught up with sits at the bottom of the pane for the rest of the
// run, and there was nothing to do about it. Display only, for as long as the page is
// loaded: the send already succeeded, so nothing here calls a route, and nothing
// anywhere is deleted. If the turn does land later it arrives as the ordinary
// transcript turn it always was.
//
// Not a timer wearing a button. The standing rule above `settlePending` is that no
// clock decides what is held, because a bubble dropped on one is dropped while its
// message is still in flight — and a control that only appeared past the grace
// window would be that same clock, deciding when the operator is allowed to act. So
// every bubble carries it, and what it means is "I am done looking at this", which
// is the one thing no observation in this component can be wrong about.
//
// `consumed` is deliberately untouched: it remembers the turns that settled
// bubbles, and a dismissed bubble settled against nothing.
//
// No storage either, unlike the ask dock's dismissals (dismissals.js). Those had to
// outlive a component rebuilt on every visit to a run; a bubble does not survive a
// remount in the first place, so there is nothing here to outlive.
function dismissPending(id) {
  const going = pending.value.find((item) => item.id === id)
  if (going) release(going)
  pending.value = pending.value.filter((item) => item.id !== id)
}

onMounted(() => {
  start()
  timer = setInterval(poll, POLL_MS)
  // Nothing fires a scroll event when a tab panel is hidden and shown again, and
  // the box comes back at the top — so the box itself is watched, and a reader
  // who was following the end is put back on it. It also covers the pane growing
  // as the first turns land, and the viewport changing under it.
  boxWatcher = new ResizeObserver(() => {
    if (following.value) stickToBottom()
  })
  boxWatcher.observe(scroller.value)
})

onBeforeUnmount(() => {
  pending.value.forEach(release)
  attachments.value.forEach((item) => {
    if (item.preview) URL.revokeObjectURL(item.preview)
  })
  disposed = true
  generation += 1
  clearInterval(timer)
  boxWatcher.disconnect()
  boxWatcher = null
})

// A respawn puts a different session behind the same run. Its transcript is a
// different file, and the server joins it to the previous ones — so this restarts
// rather than appending blindly.
watch(() => props.sessionId, () => start())

watch(() => props.view, () => {
  if (!props.assistantHistory) return
  messages.value = []
  historyGenerations.value = new Map()
  start()
})

// Following the end has to survive the renderer arriving after the turns do.
// `absorb` scrolls to the end of a pane whose bodies are still empty, and that is
// not the end once the words land; the ResizeObserver above does not catch it
// either, because a conversation long enough for this to matter has already filled
// the pane to its bound, so the box it observes never changes size. `post` so the
// DOM being measured is the one with the words in it, and `following` so a reader
// who has scrolled back is left where they are.
watch(rendererLoaded, () => {
  if (following.value) stickToBottom()
}, { flush: 'post' })

defineExpose({ total: shown, canLoadEarlier, loadEarlier, composerOpen: computed(() => composerMode.value === 'send') })
</script>

<template>
  <v-card :class="fill ? 'chat-fill' : 'mb-3'" :style="operatorStyle">
    <v-card-text>
      <div v-if="headerRow" class="d-flex flex-wrap align-center ga-2 mb-3">
        <span v-if="phase === 'loading'" class="text-body-small text-medium-emphasis">
          <v-progress-circular indeterminate size="12" width="2" class="me-2" />
          reading the transcript…
        </span>
        <span
          v-else-if="shown && !fill"
          class="text-body-small text-medium-emphasis"
        >{{ shown }} messages<template v-if="assistantHistory"> loaded</template><template v-else-if="spansSessions"> across {{ sessions.length }} sessions</template></span>
        <!-- The conversation view says what it leaves out and where the switch
             is; the transcript view says why the muted rows look the way they do. -->
        <span
          v-if="view === 'conversation' && transcriptHidden"
          class="text-body-small text-medium-emphasis transcript-note"
        >· {{ transcriptHidden }} transcript turns not shown — the working transcript is off in {{ assistantName }} settings</span>
        <span
          v-else-if="view === 'transcript'"
          class="text-body-small text-medium-emphasis transcript-note"
        >· muted rows are the working transcript, not messages to you</span>
        <v-spacer />
        <v-btn
          v-if="view === 'session' && hiddenCount"
          :prepend-icon="mdiCogOutline"
          size="small"
          variant="tonal"
          @click="showInjected = !showInjected"
        >{{ showInjected ? 'hide' : 'show' }} {{ hiddenCount }} internal</v-btn>
      </div>

      <!-- Send Privately's outcome stays until dismissed: polling clears
           `problem`, and one of these asks the operator to act. -->
      <v-alert
        v-if="privateNotice"
        type="warning"
        density="compact"
        class="mb-3 private-notice"
        role="status"
        closable
        @click:close="privateNotice = null"
      >{{ privateNotice }}</v-alert>
      <v-alert v-if="problem" type="error" density="compact" class="mb-3">
        {{ problem }}
        <v-btn
          v-if="phase === 'failed'"
          :prepend-icon="mdiRefresh"
          class="mt-2"
          variant="tonal"
          @click="start()"
        >try again</v-btn>
      </v-alert>

      <!-- The common answer today, and it must not read as "the run said nothing".
           The note comes from the server so the explanation stays in one place. -->
      <v-alert v-if="note && !messages.length" type="info" density="compact" class="mb-3">
        {{ note }}
      </v-alert>

      <div v-if="canLoadEarlier && !fill" class="d-flex mb-3">
        <v-btn
          :prepend-icon="mdiUnfoldMoreHorizontal"
          variant="tonal"
          size="small"
          @click="loadEarlier"
        >earlier messages</v-btn>
      </div>
      <v-alert v-if="historyHasGap" type="info" density="compact" class="mb-3">
        Some messages between the displayed exchanges are not loaded. Use earlier messages to fill the gap.
      </v-alert>

      <div ref="scroller" class="chat" @scroll="onScroll">
        <details v-if="wrappers.length" class="wrapper-details text-body-small">
          <summary>{{ wrappers.length }} empty tool wrappers · details</summary>
          <template v-for="message in wrappers" :key="message.id ?? message.seq">
            <div v-for="(tool, index) in message.tools" :key="index">
              <strong>{{ tool.name }}</strong> · {{ tool.status }}
              <pre>{{ tool.raw_input }}</pre>
              <pre v-if="tool.raw_output">{{ tool.raw_output }}</pre>
            </div>
          </template>
        </details>
        <div
          v-for="message in visible"
          :key="message.id ?? message.seq"
          class="turn"
          :class="[`turn-${side(message)}`, `ground-${ground(message)}`, { 'turn-transcript': muted(message), 'turn-rotation': message.comms_kind === 'rotation', 'turn-digest': !!message.digest, 'said-capped': chatScrollLongMessages }]"
          :style="peerStyle(message)"
        >
          <!-- A Send Privately reference (issue 646): the line the agent was given
               is instructions for it, so the operator sees that one was sent. -->
          <div v-if="message.private" class="d-flex align-center flex-wrap ga-2 text-body-small private-entry">
            <span class="text-body-medium"><v-icon :icon="mdiLockOutline" size="small" class="me-1" aria-hidden="true" />Private message sent<template v-if="message.private.purpose">: {{ message.private.purpose }}</template></span>
            <span class="text-medium-emphasis">· delivered</span>
            <span
              v-if="privateRemoved(message)"
              class="text-medium-emphasis inferred"
              title="inferred: the session has ended, and the platform deletes private files when a session ends"
            >· removed with the session (inferred)</span>
            <span class="text-medium-emphasis" :title="message.at || ''">{{ ago(message.at, now) }}</span>
          </div>
          <div v-else class="d-flex align-center ga-2 text-body-small text-medium-emphasis">
            <span>{{ speaker(message) }}</span>
            <span v-if="assistantHistory && message.generation != null">· generation {{ message.generation }}</span>
            <span v-if="message.kind !== 'said'">· internal</span>
            <!-- The harness's own turn, in the view that draws them (issue 488):
                 said so in the header as well as by the muting, because a
                 phone's contrast does not always survive an opacity. -->
            <span v-if="muted(message)">· transcript</span>
            <!-- A turn the server merged in from the session's ask channel: your
                 answer really is yours and the question really is the agent's,
                 but neither is in the transcript, so neither is presented as if
                 it were. See lmer_platform.transcripts on the merge. -->
            <span v-if="message.via === 'ask'">· ask channel</span>
            <!-- A record from the session's bus: what kind of thing was said
                 (a note, a milestone, a question, an answer — a late one says
                 so), beside who said it. A plain message carries no chip. -->
            <span v-if="message.comms_kind">· {{ message.comms_kind }}</span>
            <template v-if="message.digest?.run">
              <span>·</span>
              <button
                v-if="digestRef(message)"
                type="button"
                class="digest-run"
                :title="digestRef(message).key"
                @click="dispatchRunRef(digestRef(message))"
              >{{ message.digest.run.label || message.digest.run.slug }}</button>
              <span v-else>{{ message.digest.run.label || message.digest.run.slug }}</span>
            </template>
            <!-- A terminal line rebuilt from keystrokes, not read: it is a
                 prediction of what the human typed, and an edited or completed
                 line can differ from it. Marked so the people reading the
                 mirror — here and in the connected threads — can see which
                 lines are one. -->
            <span
              v-if="message.fidelity === 'reconstructed' || message.fidelity === 'confirmed'"
              class="reconstructed"
              title="rebuilt from keystrokes: what was typed may differ"
            >· typed</span>
            <!-- Said here because the run said it, but addressed elsewhere: a
                 `lmer-signal post --thread` goes into a thread this session is
                 not connected to. Without this line the operator reading the
                 pane is being addressed by a message that was not for them. -->
            <a
              v-if="threadLink(message)"
              :href="threadLink(message)"
              target="_blank"
              rel="noopener"
              class="text-medium-emphasis"
              :title="message.thread"
            >· ↗ posted into a thread</a>
            <span
              v-else-if="message.thread"
              class="text-medium-emphasis"
            >· ↗ posted into a thread</span>
            <span :title="message.at || ''">{{ ago(message.at, now) }}</span>
            <v-spacer />
            <CopyButton v-if="message.text" :text="message.text" />
          </div>

          <!-- Yours verbatim, the agent's rendered. See the header comment for
               why the two halves are not treated the same, and Markdown.vue for
               what makes the second one safe. Both carry `said`, because the cap
               that keeps one turn from filling the pane is a property of a turn,
               not of how it was rendered. -->
          <button
            v-if="message.text && message.digest"
            type="button"
            class="digest-toggle text-body-small"
            :aria-expanded="openDigests.has(message.id)"
            @click="toggleDigest(message)"
          >{{ openDigests.has(message.id) ? 'hide details' : digestPreview(message) }}</button>
          <p
            v-if="message.text && (
              message.role === 'user' || message.role === 'platform'
            )"
            class="text-body-medium said plain"
            v-show="!message.digest || openDigests.has(message.id)"
          >{{ opening(message) }}</p>
          <!-- A watch firing: the condition it was armed on and the line that
               fired it, which the server has already dug out of the harness's
               injection markup and decoded (lmer_platform.transcripts). Its own
               line rather than either half of the split above — it is not prose
               to render and it is not something the operator sent — and keyed on
               the role, so how a turn is drawn still follows who it is from. -->
          <p
            v-else-if="message.text && message.role === 'monitor'"
            class="text-body-small said watch"
          >{{ message.text }}</p>
          <Markdown
            v-else-if="message.text"
            :text="opening(message)"
            :files="files"
            class="text-body-medium said"
          />
          <button
            v-if="isLong(message) && (!message.digest || openDigests.has(message.id))"
            type="button"
            class="long-toggle text-body-small"
            :aria-expanded="openLong.has(message.id)"
            @click="toggleLong(message)"
          >{{ openLong.has(message.id) ? 'show less' : `show all ${message.text.length.toLocaleString('en-US')} characters` }}</button>
          <!-- After the text, because what was dropped is after it: a message
               keeps its beginning, the part a reader needs first (issue 724). -->
          <p
            v-if="message.truncated && !message.private"
            class="text-body-small text-medium-emphasis mt-1 mb-1"
          >
            … the rest of this message was cut — the terminal has all of it
          </p>

          <!-- What you attached, from the session's own store — the same image
               the bubble showed locally while the turn was in flight, now
               readable on any device that loads the page. Under the text and not
               instead of it: the path stays visible, because it is what the
               agent was actually given. -->
          <div v-if="message.uploads.length" class="attached">
            <template v-for="name in message.uploads" :key="name">
              <img
                v-if="!missingUploads.has(uploadUrl(name, message))"
                :src="uploadUrl(name, message)"
                :alt="name"
                class="attached-thumb"
                @error="noteMissing(uploadUrl(name, message))"
              >
            </template>
          </div>

          <!-- What the message carried on the bus (issue 702): every speaker's,
               openable in the document viewer. -->
          <AttachmentCards
            v-if="message.attachments?.length"
            :attachments="message.attachments"
            :place="assistantHistory ? 'assistant' : 'run'"
          />

          <!-- Tools are collapsed to a line each: name, what it acted on, and
               whether it failed. A wall of JSON is what the terminal is for.

               On the action ground even inside a turn that said something as
               well: a said turn with tool rows is one turn holding two kinds of
               content, and what the agent *did* is the second kind. Inside a turn
               that is already internal the ground is the same colour, which is
               right — that turn is machinery all the way down. -->
          <div v-if="message.tools.length" class="tools ground-action">
            <div
              v-for="(tool, index) in message.tools"
              :key="index"
              class="d-flex ga-2 align-start text-body-small"
            >
              <v-icon
                v-if="tool.status === 'failed'"
                :icon="mdiAlertCircleOutline"
                color="error"
                size="small"
              />
              <span :class="tool.status === 'failed' ? 'text-error' : 'text-medium-emphasis'">
                <strong>{{ tool.name }}</strong>
                <template v-if="tool.detail"> · {{ tool.detail }}</template>
                <template v-if="tool.status === 'pending'"> · running</template>
                <template v-if="tool.error"> — {{ tool.error }}</template>
                <details v-if="tool.wrapper" class="wrapper-details">
                  <summary>tool details</summary>
                  <pre>{{ tool.raw_input }}</pre>
                  <pre v-if="tool.raw_output">{{ tool.raw_output }}</pre>
                </details>
              </span>
            </div>
          </div>
        </div>

        <!-- Sent, not yet in the transcript — and on the operator's ground like
             everything else you sent, because that is what it is.

             Past the grace window `pendingLabel` has nothing to say, and then this
             is drawn as the plain message it is taken to be: the caption is what
             makes a bubble look provisional, so a bubble nothing is going to
             confirm must not keep one (issue 254). -->
        <div
          v-for="item in pending"
          :key="item.id"
          class="turn turn-user ground-operator"
          :class="{ 'said-capped': chatScrollLongMessages }"
        >
          <div class="d-flex align-center ga-1 text-body-small text-medium-emphasis">
            <span>
              you<template v-if="pendingLabel(item)"> · {{ pendingLabel(item) }}</template>
            </span>
            <!-- On the bubble it removes, and on these bubbles only: what gets
                 stuck is a message the transcript never wrote down, and a turn read
                 back from the transcript would come straight back on the next poll.
                 See dismissPending on what it does and does not do. -->
            <v-btn
              :icon="mdiClose"
              size="small"
              variant="text"
              density="comfortable"
              aria-label="stop showing me this message"
              @click="dismissPending(item.id)"
            />
            <v-spacer />
            <CopyButton v-if="item.text" :text="item.text" />
          </div>
          <p class="text-body-medium said plain">{{ item.text }}</p>
          <!-- What was attached, from the file still in the browser: this needs
               no route and no round trip, and it is what makes a paste read as a
               paste in the seconds before the transcript has the turn. Once the
               turn lands, the same image is shown from the store instead. -->
          <div v-if="item.attachments?.length" class="attached">
            <template v-for="attachment in item.attachments" :key="attachment.name">
              <img
                v-if="attachment.preview"
                :src="attachment.preview"
                :alt="attachment.name"
                class="attached-thumb"
              >
            </template>
          </div>
        </div>
      </div>

      <!-- A run stopped on a question has no session to type into: the answer is a
           distinct action, and an input box here would go nowhere. See
           composerMode. -->
      <v-alert v-if="composerMode === 'answer'" type="warning" density="compact" class="mt-3">
        This run stopped to ask you something and has already exited, so there is
        nothing to type into. Use the answer box above: the run is respawned with
        your answer, and the fresh session is what records it.
      </v-alert>

      <p
        v-else-if="composerMode === 'closed'"
        class="text-body-small text-medium-emphasis mt-3 mb-0"
      >
        Recorded conversation, not a live one: this session has exited. Its
        transcript is kept after the container goes, which is why the history above
        is still readable.
      </p>

      <template v-else>
        <!-- The session asked a proper question and is waiting on the channel for
             it. Typing here still works, but these keystrokes go to the harness's
             current focus — a permission dialog or an open menu eats them, and
             nothing on this side can tell. The reply box above cannot be
             misdelivered, so point at it rather than removing the composer. -->
        <v-alert v-if="askPending" type="warning" density="compact" class="mt-3">
          This session asked you something through its ask channel — reply in the
          box above. Text typed here goes to whatever the session's terminal is
          showing right now, which may be a menu rather than its prompt.
        </v-alert>

        <!-- Send is a labelled control on its own row, and there are two ways to
             reach it. The row is the phone's way and it is the one that has to
             work: this fleet is driven from a phone, where Enter has to stay a
             newline (below), so the key is a convenience and the button is the
             affordance. `.send-row` (style.css, shared by the three composers)
             is what makes it a thumb target rather than a corner icon.

             It used to be a 28px icon in the field's `append-inner` slot, on the
             argument that a corner the field already occupies costs no layout.
             What that missed is where the tap lands: the field's whole surface
             focuses the textarea and raises the keyboard, so an icon inside it
             competes with the one thing the operator is trying not to do, at a
             size the app's own one-handed-use rule exempts
             (`.v-btn:not(.v-btn--icon)`). Reported live (issue 194): messages typed
             in this pane never reached the session, because there was no way to
             send one — "newlines from the app aren't sending" is what an Enter
             that inserts a newline feels like when nothing else leaves.

             Keys (issue 663): composerKeys.js holds the one rule for all three
             boxes. Enter sends and Shift+Enter is a new line, unless the platform's
             "Enter sends" setting is off or the device is touch-first. A phone's
             return key is the only way it can type a newline, so there Enter stays
             a newline and this button sends. Ctrl/Cmd+Enter sends in every mode.

             The hint leads with the tap for the same reason the button exists: the
             way in that always works is the one an operator must not have to
             already know. -->
        <!-- The drop target is the whole composer rather than a dashed rectangle
             of its own: a screenshot is dragged at the place you were about to
             type, and a separate target is one more thing to aim at. `.prevent`
             on dragover is what stops the browser from navigating away to the
             file — the default action for a drop anywhere on a page. -->
        <div
          class="composer"
          :class="{ 'composer-drop': dragging }"
          @dragover.prevent="dragging = true"
          @dragenter.prevent="dragging = true"
          @dragleave="dragging = false"
          @drop.prevent="onDrop"
        >
          <!-- Staged, not sent: these go when the message does. Each row is the
               file as the operator will recognise it — the thumbnail for an
               image — with the remove control on the row it removes. -->
          <div v-if="attachments.length" class="attachments mt-3">
            <div v-for="item in attachments" :key="item.id" class="attachment">
              <img
                v-if="item.preview"
                :src="item.preview"
                :alt="item.name"
                class="attachment-thumb"
              >
              <v-icon v-else :icon="mdiFileDocumentOutline" size="small" />
              <span class="attachment-name text-body-small">{{ item.name }}</span>
              <!-- Images only, because there is nothing to draw on otherwise —
                   and the same test that decided the thumbnail decides this.
                   Disabled during a send for the reason the remove control below
                   is: accepting a mark replaces the staged file, and replacing
                   one whose upload is in flight would send the marks nowhere. -->
              <v-btn
                v-if="item.preview"
                :icon="mdiDraw"
                :disabled="sending"
                size="small"
                variant="text"
                density="comfortable"
                :aria-label="`mark up ${item.name}`"
                @click="markUp(item.id)"
              />
              <!-- Disabled while a send is in flight, like the field and the
                   attach button. Without it, ✕ removed the row while the upload
                   of that very file carried on and its path went into the
                   message: the tray had told the operator they pulled it back,
                   and they had not (!272 review). A send is seconds, and "you
                   cannot unsend this now" is the honest state. -->
              <v-btn
                :icon="mdiClose"
                :disabled="sending"
                size="small"
                variant="text"
                density="comfortable"
                :aria-label="`remove ${item.name}`"
                @click="unstage(item.id)"
              />
            </div>
          </div>

          <v-textarea
            v-model="draft"
            :disabled="sending"
            :label="composerLabel"
            :hint="`Tap send below — ${enterHint}. Attach or paste a file and it goes with the message. Typed into the session, then read back from its transcript — so it appears here with a delay`"
            persistent-hint
            rows="2"
            auto-grow
            max-rows="6"
            autocapitalize="sentences"
            class="mt-3"
            @paste="onPaste"
            @keydown.enter="composerKeydown($event, send)"
          >
            <template v-if="$slots['composer-inner']" #append-inner>
              <slot name="composer-inner" />
            </template>
          </v-textarea>
          <!-- The picker is hidden and driven from the button below, because a
               bare file input cannot be made a comfortable tap target and reads
               as nothing on a phone. On a phone that button is also the camera
               roll — the same dialog, which is why there is no separate "take a
               photo" affordance to keep in step. Outside the send row: what is
               in that row is what an operator can tap, and a hidden element in
               it is indistinguishable from a control that disappears at some
               width (tests/test_platform_web_composer.py). -->
          <PrivateSend
            v-if="privateOpen"
            :session-id="sessionId"
            :workspace-id="workspaceId"
            :send-paused="sendPaused"
            @close="privateClosed"
            @sent="privateSent"
          />
          <!-- Only while something is being marked up: the component is a
               separate chunk, and mounting it unconditionally would fetch a
               canvas editor for every conversation anybody opens. -->
          <SketchPad
            v-if="marking !== null"
            :model-value="true"
            :file="markingFile"
            @update:model-value="marking = null"
            @marked="useMarked"
          />

          <input
            ref="picker"
            type="file"
            multiple
            :accept="ACCEPT"
            class="d-none"
            aria-hidden="true"
            tabindex="-1"
            @change="onPick"
          >
          <div class="send-row">
            <v-btn
              :prepend-icon="mdiPaperclip"
              :disabled="sending"
              variant="tonal"
              size="large"
              aria-label="attach a file to this message"
              @click="picker?.click()"
            >attach</v-btn>
            <!-- The label goes below the composer's narrow width (`.composer` is the
                 container), leaving the lock and its tooltip. -->
            <v-tooltip text="Send privately" location="top" open-on-focus>
              <template #activator="{ props: tooltip }">
                <v-btn
                  v-bind="tooltip"
                  ref="privateButton"
                  :prepend-icon="mdiLockOutline"
                  :disabled="sending || sendPaused"
                  class="private-button"
                  variant="tonal"
                  size="large"
                  aria-label="Send privately"
                  @click="privateOpen = true"
                ><span class="private-label">private</span></v-btn>
              </template>
            </v-tooltip>
            <v-spacer v-if="!$slots['composer-status']" />
            <!-- What the session's harness is doing, beside the send it is about to
                 receive. A slot, so the pane that knows the session decides what goes
                 here; the run view's composer has none. It takes the spacer's place. -->
            <span v-if="$slots['composer-status']" class="composer-status">
              <slot name="composer-status" />
            </span>
            <v-btn
              :prepend-icon="mdiSend"
              :loading="sending"
              :disabled="sendPaused || (!draft.trim() && !attachments.length)"
              color="primary"
              variant="tonal"
              size="large"
              aria-label="send to this session"
              @click="send"
            >send</v-btn>
          </div>
        </div>
      </template>
    </v-card-text>
  </v-card>
</template>

<style scoped>
.turn-rotation {
  border-block: 1px solid rgba(var(--v-theme-on-surface), 0.25);
  padding-block: 1rem;
}
.digest-run,
.digest-toggle {
  background: transparent;
  border: 0;
  padding: 0;
  color: inherit;
  text-align: start;
}
.digest-run {
  text-decoration: underline;
}
.long-toggle {
  background: transparent;
  border: 0;
  padding: 6px 0;
  color: rgb(var(--v-theme-primary));
  cursor: pointer;
}
/* Wrap between the header's parts, never inside one: a run label beside the
   kind chip otherwise squeezes "lmer platform" onto two lines. */
.turn-digest > .d-flex {
  flex-wrap: wrap;
  row-gap: 0;
}
.turn-digest > .d-flex > span {
  white-space: nowrap;
}
.turn-digest > .d-flex > .v-spacer {
  display: none;
}
.turn-digest > .d-flex > :last-child {
  margin-inline-start: auto;
}
.digest-toggle {
  display: block;
  width: 100%;
  overflow: hidden;
  white-space: nowrap;
  text-overflow: ellipsis;
}
/* A conversation is a column of turns, not a table: the only layout decisions
   here are the gap between them and which side a turn leans to.
   And a bound, because a transcript has hundreds of turns and this view no
   longer sits at the bottom of the page where it could simply grow: it is a tab
   panel with a composer under it. The bound is a share of the viewport rather
   than a pixel count — a pixel count is a small box on a desktop and still too
   tall for a phone — and a maximum rather than a height, so three turns are a
   short card instead of a mostly empty one. */
.chat {
  display: flex;
  flex-direction: column;
  gap: 14px;
  max-height: 50vh;
  max-height: 50dvh;
  overflow-y: auto;
}
/* `overflow: visible`: a v-card clips, and a clipping flex item loses the automatic
   minimum that keeps the composer from being squeezed. */
.chat-fill {
  display: flex;
  flex-direction: column;
  flex: 1 1 0;
  overflow: visible;
}
.chat-fill > :deep(.v-card-text) {
  display: flex;
  flex-direction: column;
  flex: 1 1 0;
}
.chat-fill .chat {
  flex: 1 1 0;
  min-height: 8rem;
  max-height: none;
}
/* Vuetify's v-alert is `flex: 1 1`: in this column a failed poll's alert took a
   share of the pane's height equal to the conversation's (issue 646). */
.chat-fill :deep(.v-alert) {
  flex: none;
}

/* The wrap is declared here, on the bubble, rather than on each kind of content
   inside it: a long path or URL is routine in every one of them, and the message
   body was the only one that said so. What the operator reported was a *tool row*
   — a `Bash` line whose detail was a curl at a long API URL — whose span is a flex
   item, so its min-content width is that whole URL, and `.chat`'s `overflow-y:
   auto` makes the other axis `auto` too: that is the horizontal scrollbar under
   the conversation. Measured at 129px of overflow in a 689px pane, the width the
   report came from.

   `anywhere` and not `break-word`, which is the whole reason one of them fixes
   this: only `anywhere` reduces the min-content contribution, and min-content is
   what a flex item refuses to shrink below. `break-word` measures the same 129px.

   Inherited, so a fourth kind of content cannot arrive without it — and inherited
   is also why Markdown.vue's fences are untouched: `overflow-wrap: normal` on the
   <pre> and its <code> is a rule on those elements and beats a value coming down
   from here, so a command still scrolls in its own box instead of reflowing. */
.wrapper-details,
.turn {
  overflow-wrap: anywhere;
}

.turn {
  min-width: 0;
  max-width: 92%;
  border-radius: 10px;
  padding: 4px 10px 6px;
}

/* The colour coding, and only which class gets which: the tones themselves are
   the theme's, defined for both schemes in main.js so switching repaints them
   (tests/test_platform_web_theme.py holds that seam).
   Painted through the variables Vuetify emits rather than with `color=` on a
   v-sheet, because that prop also forces the text colour — and the text here is
   deliberately the emphasis classes' — and because a background is all that is
   wanted: a sheet brings elevation to a bubble that needs none. */
.ground-agent {
  background: rgb(var(--v-theme-chat-agent));
}

.ground-operator {
  background: var(--chat-operator-ground, rgb(var(--v-theme-chat-operator)));
}

.ground-action {
  background: rgb(var(--v-theme-chat-action));
}

.ground-peer {
  background: var(--chat-peer-ground, rgb(var(--v-theme-chat-peer)));
}

.ground-relay {
  background: rgb(var(--v-theme-chat-relay));
}

/* The tool rows as a block, so one turn's actions are one shape rather than a
   stack of striped lines. `start` is stated rather than inherited: an injected turn
   carries the operator's role without being the operator's words, so machine text
   must read left-to-right whatever a future lean does to the bubble around it. */
.tools {
  border-radius: 8px;
  padding: 3px 8px;
  margin-top: 4px;
  text-align: start;
}

/* What you said leans right, so a thumb-scroll can tell the two sides apart
   without reading either. The BUBBLE leans — the words in it do not: right-justified
   prose has a ragged left edge, which is where the eye returns for every line (the
   operator, on reading their own messages back). So no text-align here at all, and
   the inherited `start` is what a turn of yours gets. */
.turn-user {
  align-self: flex-end;
}

/* One turn's body, whichever of the two ways it is rendered — the class is on
   the <p> and on the <Markdown>, whose root element it reaches because a child
   component's root carries its parent's scope too. The bound is what both halves
   share: tool output and pasted files are routine in these transcripts, and a
   single message taller than the pane would fill it and push every other turn
   out of reach — rendering only made that more likely, because a list or a table
   is taller than the text it came from. The wrap that used to be declared here is
   now the turn's, which is where every kind of content in a bubble inherits it
   from; a body is no longer the only part of one that can hold a URL. Scroll
   chaining is left alone deliberately — reaching the end of a message has to
   carry on scrolling the conversation, or a thumb gets stuck in one bubble. */
/* The one chip in the header that is a caveat rather than a label: it says the
   line beside it was rebuilt rather than read (spec 407 §3.4). Dotted, so it
   reads as provisional next to the flat text of the others. */
.reconstructed {
  border-bottom: 1px dotted currentColor;
  cursor: help;
}

.said {
  margin: 2px 0 4px;
}

/* The cap is the operator's choice (off by default): without it a
   long message is shown whole and the feed is the one scroll area. */
.said-capped .said {
  max-height: 30vh;
  max-height: 30dvh;
  overflow-y: auto;
}

/* A watch firing, on the action ground its turn already has: two short lines of
   machine text, so they keep their newline like the verbatim half does. No
   colour of its own — see the header on why this is the third ground and not a
   fourth. */
.watch {
  white-space: pre-wrap;
}

/* The harness's own turns in the transcript view (issue 488): tool calls, watch
   events, hook re-prompts, prose nobody posted. Muted rather than recoloured —
   the ground still says who, and `currentColor` keeps this inside the theme —
   with a dashed edge so a row reads as "recorded", not "said to you", before
   any of its words do. */
.turn-transcript {
  opacity: 0.72;
  border-inline-start: 2px dashed currentColor;
  padding-inline-start: 8px;
}

.turn-transcript .said {
  font-size: 0.92em;
}

.transcript-note {
  min-width: 0;
}

/* What you sent, shown as sent. Transcript text carries its own newlines and
   collapsing them would run a formatted line into one paragraph. The rendered
   half needs no counterpart here: everything inside it is styled by Markdown.vue,
   which is also where the rules that reach into injected markup have to live. */
.said.plain {
  white-space: pre-wrap;
}

/* The composer is the drop target (issue 246), so it needs to be one region
   rather than a textarea and a button row that happen to sit together. The
   outline appears only while something is over it: a permanent dashed border
   would be chrome on the one control this pane is mostly used for, and the app's
   own tone tokens are used so it reads the same in both themes. */
.composer {
  container-type: inline-size;
  border-radius: 8px;
  outline: 2px dashed transparent;
  outline-offset: 4px;
  transition: outline-color 120ms linear;
}

@container (max-width: 420px) {
  .private-label {
    display: none;
  }
  .private-button :deep(.v-btn__prepend) {
    margin-inline: 0;
  }
}

/* Takes the row's spare width (the spacer's job) and holds the chip to its end, beside
   send. The basis is fixed, so the label never decides where the row wraps: a flex
   container breaks lines by each item's basis, and a basis taken from the label
   would flip the row between one line and two, moving the input, whenever the label
   changed. Within its line the chip grows into what is left and truncates when that is
   short of its label. It does not shrink below the basis, which is room for the icon
   and a time such as "12m 06s", the part of the label that must not be cut. */
.composer-status {
  display: flex;
  flex: 1 0 5.5rem;
  align-items: center;
  justify-content: flex-end;
  min-width: 0;
}

.composer-drop {
  outline-color: rgb(var(--v-theme-primary));
}

/* Staged files: a column of rows rather than a strip of tiles, because the name
   is what identifies a text file and a phone has no room for a name beside a
   tile. `min-width: 0` on the name is what lets a long one ellipsise instead of
   pushing the remove control off the row. */
.attachments {
  display: flex;
  flex-direction: column;
  gap: 6px;
}

.attachment {
  display: flex;
  align-items: center;
  gap: 8px;
}

.attachment-name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

/* Small enough that five of them do not push the composer off a phone screen,
   and `cover` so a tall screenshot still reads as a picture of something rather
   than as a sliver. */
.attachment-thumb {
  width: 40px;
  height: 40px;
  border-radius: 4px;
  object-fit: cover;
}

/* An image inside a turn — the bubble's local preview while it is in flight, and
   the stored file once the turn is in the transcript. Bounded by the pane rather
   than by its own pixels: a screenshot is wider than this column and taller than
   the conversation, and `auto` height is what keeps it from being squashed. */
.attached {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin: 4px 0;
}

.attached-thumb {
  max-width: 100%;
  max-height: 30vh;
  max-height: 30dvh;
  width: auto;
  height: auto;
  border-radius: 6px;
}

.wrapper-details pre {
  white-space: pre-wrap;
  max-height: 20rem;
  overflow: auto;
}
</style>
