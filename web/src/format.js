// Presentation helpers shared by the views.

// Run states carry different urgency; the label and tone come from one place so
// a badge never disagrees with a filter. Keep in step with
// lmer_platform.inventory.RUN_STATES.
const STATE_META = {
  running: { label: 'running', tone: 'live' },
  stuck_teardown: { label: 'stuck teardown', tone: 'attention' },
  // Not 'live' and not 'bad': the process is up but the platform lost its only
  // view of it (the host terminal died with a daemon restart and the container
  // did not answer), so nothing is being recorded. Rendering that as a healthy
  // green row is the exact lie this state exists to stop.
  detached: { label: 'detached — not being recorded', tone: 'attention' },
  held: { label: 'held', tone: 'idle' },
  feedback: { label: 'wants a look', tone: 'attention' },
  waiting_on_you: { label: 'waiting on you', tone: 'attention' },
  yielded: { label: 'yielded', tone: 'attention' },
  parked: { label: 'parked', tone: 'idle' },
  failed: { label: 'failed', tone: 'bad' },
  crashed: { label: 'crashed', tone: 'bad' },
  dormant: { label: 'dormant', tone: 'idle' },
  complete: { label: 'complete', tone: 'done' },
  unknown: { label: 'unreadable', tone: 'bad' },
}

const ATTENTION_LABELS = {
  question: 'asked you a question',
  // Deliberately different words from `question`: that run has exited and
  // answering it starts a container, while this one is up and waiting on a
  // reply. Same urgency, different consequence, so the row must not read the
  // same. Keep in step with lmer_platform.inventory.ATTENTION_REASONS.
  live_question: 'is waiting on your reply',
  feedback: 'wants you to look at something',
  yield: 'stopped for your review',
  critical_error: 'hit an unrecoverable error',
  crashed: 'died unexpectedly',
  unreadable: 'run state could not be read',
  cap_reached: 'hit the followup round cap',
  slot_contention: 'is blocking queued work',
  // Not 'is idle', which is what the row already says elsewhere and is not why
  // this needs a person: the session is *up* and its agent stopped producing
  // anything without its run ever recording a stop — a provider refusal, or
  // something else that ended a turn it never came back from (#243). The note
  // beside it says how long, and how confidently that was decided.
  stalled: 'stopped responding',
  stuck_teardown: 'is stuck ending its session',
}

// Tones are this domain's urgency vocabulary; Vuetify colours are how a chip or
// an alert renders one. Translating in a single place is what keeps a badge from
// disagreeing with a card edge, and keeps format.js importable by plain Node —
// these are colour *names*, defined by the theme in main.js.
const TONE_COLORS = {
  live: 'success',
  attention: 'warning',
  bad: 'error',
  idle: 'tone-idle',
  done: 'tone-done',
}

// Service slots (#245). Separate from STATE_META rather than an extension of
// it: these describe a *slot*, not a run, and one shared map would leave half
// its keys meaningless on either side. Keep in step with
// lmer_platform.slots.SLOT_STATES.
//
// The tones are the same ramp read as "can I use this", and the two failures
// are separated because they are fixed in different places — start the service,
// or edit the config. The icons are not decoration: the ramp alone hands a
// red/green-blind operator the same muddy tone for the usable row and the
// broken one.
const SLOT_META = {
  free: { label: 'free', tone: 'live', icon: 'blank-circle' },
  occupied: { label: 'in use', tone: 'idle', icon: 'circle' },
  service_down: { label: 'service not running', tone: 'attention', icon: 'alert' },
  misconfigured: { label: 'misconfigured', tone: 'bad', icon: 'alert-circle' },
  unknown: { label: 'not checked yet', tone: 'idle', icon: 'help-circle' },
}

export function stateMeta(state) {
  return STATE_META[state] || { label: state || 'unknown', tone: 'idle' }
}

// An unknown slot state paints and names itself rather than rendering blank —
// a daemon newer than this bundle is what produces one.
export function slotMeta(state) {
  return SLOT_META[state] || { label: state || 'unknown', tone: 'idle', icon: 'alert' }
}

// One definition, so the row's wording and the spawn dialog's picker cannot
// disagree about which slots are on offer.
export function slotIsFree(slot) {
  return slot?.state === 'free'
}

// An unmapped tone must still paint something: an undefined colour renders as an
// unstyled chip, which reads as "nothing to see here" — the one thing a state the
// UI does not understand must not look like.
export function toneColor(tone) {
  return TONE_COLORS[tone] || TONE_COLORS.idle
}

export function attentionLabel(reason) {
  return ATTENTION_LABELS[reason] || reason
}

// The daemon decides which attention waits on the operator (#755); a stalled run
// keeps its label but leaves the title and every "need you" count. A daemon older
// than this bundle sends no flag, and its entries all count, as they used to.
export function waitsOnOperator(run) {
  return !!run?.attention && run.attention.waits_on_operator !== false
}

// What one entry on a session's ask channel is, in a word (T40). Here rather than
// in a component because two views render the same entries — the dock above the
// tabs and the record in the lmer tab — and a channel that called the same
// question "closed" in one and "unanswered" in the other would be two accounts of
// what happened to it.
//
// `answered` before `closed`, always: an answer that raced the session's close is
// still the operator's work and still what the session reads if it comes back for
// it (ask_channel/protocol.py argues this once, for both ends).
//
// `live` is a fact about the session rather than about the entry, and it is what
// separates the last two: "open" on a session that has exited reads as an
// invitation to answer something nothing will ever read.
export function askEntryLabel(entry, live = false) {
  if (!entry) return ''
  if (entry.kind === 'note') return 'note'
  if (entry.answered) return 'answered'
  if (entry.closed) return 'closed by the session'
  return live ? 'open' : 'unanswered'
}

// The two halves of one exchange, and the ink each label is written in (#254).
// The operator, reading a channel back: "clearly have a 'QUESTION' and 'ANSWER'
// label that could be color coded". Here for askEntryLabel's reason — the dock and
// the record render the same entries, and two views that painted the operator's own
// words differently would be two accounts of who said what.
//
// Colour names off the theme rather than tones off TONE_COLORS, deliberately:
// success/warning/error are this app's *urgency* vocabulary, and a green ANSWER on
// every settled question would spend the ramp's loudest ink on the ordinary case —
// on a view where nothing is urgent, because everything on it has already happened.
// What is left is the grammar the conversation already reads by (main.js): the warm
// accent is what *you* sent — `chat-operator` is a wash of `primary`, and AskBox's
// option chips, which are your words too, are `primary` — and the agent's side is
// neutral. Both keys are defined in both schemes, so the switcher repaints them.
//
// Colour is never the whole signal: the label is a word, and it says which half of
// the exchange starts there whether or not the two tones are told apart.
const ASK_PART_COLORS = {
  question: 'tone-idle',
  answer: 'primary',
}

// An unknown part paints itself neutral rather than nothing: an undefined colour
// renders `text-undefined`, which is a label in the body ink — indistinguishable
// from the message it is supposed to be labelling.
export function askPartColor(part) {
  return ASK_PART_COLORS[part] || ASK_PART_COLORS.question
}

// Relative time, because "3m ago" answers the question an operator actually has.
// Absolute timestamps stay available as tooltips.
export function ago(iso, now = Date.now()) {
  if (!iso) return 'never'
  const then = Date.parse(iso)
  if (Number.isNaN(then)) return 'unknown'
  const seconds = Math.max(0, Math.round((now - then) / 1000))
  if (seconds < 45) return `${seconds}s ago`
  const minutes = Math.round(seconds / 60)
  if (minutes < 45) return `${minutes}m ago`
  const hours = Math.round(minutes / 60)
  if (hours < 36) return `${hours}h ago`
  return `${Math.round(hours / 24)}d ago`
}

// A span of seconds as the shortest thing that answers "how long". The sibling of
// `ago()` and deliberately on its own thresholds-in-step with it: a duration and
// an age in the same dimmed line must not disagree about when minutes become
// hours, and the only way to guarantee that is one set of numbers written twice
// next to each other.
//
// It takes seconds rather than a timestamp because its one caller has seconds: the
// idle reading is measured by a monotonic clock inside the session's container
// (lmer_cli.supervisor), and re-deriving it from a timestamp against *this*
// machine's clock is how a phone with a skewed clock reports a busy session as
// abandoned. Null in and null out, because absent is the ordinary case — a run
// with no live session, or one whose image is too old to report it — and a caller
// renders nothing rather than "idle unknown".
export function duration(seconds) {
  if (seconds === null || seconds === undefined) return null
  const value = Number(seconds)
  if (!Number.isFinite(value)) return null
  const total = Math.max(0, Math.round(value))
  if (total < 45) return `${total}s`
  const minutes = Math.round(total / 60)
  if (minutes < 45) return `${minutes}m`
  const hours = Math.round(minutes / 60)
  if (hours < 36) return `${hours}h`
  return `${Math.round(hours / 24)}d`
}

// When the orchestrator last looked at this run, and whether that was too long
// ago (issue #244). It renders the daemon's verdict rather than reaching one: a
// row deciding for itself would mark runs the assistant is never told about.
//
// The two wordings are different facts. "checked 12m ago" means something read
// the run; "unchecked 4h" means nothing has, timed from whatever last restarted
// the clock — a read, a digest already sent, or first sight. Saying "checked" on
// the strength of the last would be the row inventing a look nobody took.
//
// The age is `duration()`'s whole hours, while the digest renders "4h20m": the row
// is scanned, the digest is read. Null renders nothing, and null is ordinary — a
// just-seen run is neither checked nor quiet yet.
export function checkinLabel(checkin, now = Date.now()) {
  if (!checkin) return null
  if (checkin.stale) {
    const waited = duration(checkin.age_seconds)
    return waited ? `unchecked ${waited}` : null
  }
  return checkin.checked_at ? `checked ${ago(checkin.checked_at, now)}` : null
}

export function ledgerSummary(ledger) {
  if (!ledger || !ledger.total) return null
  const parts = [`${ledger.done}/${ledger.total} tasks`]
  if (ledger.in_flight && ledger.in_flight.length) {
    parts.push(`${ledger.in_flight.join(', ')} in flight`)
  }
  return parts.join(' · ')
}

// A published port is only useful as something to open, and the daemon publishes
// host==container, so one number identifies both.
export function portUrl(port, hostname) {
  const host = hostname || window.location.hostname
  return `http://${host}:${port.host}/`
}

export function shortTarget(target) {
  if (!target) return null
  try {
    const url = new URL(target)
    const tail = url.pathname.split('/').filter(Boolean).slice(-2).join('/')
    return tail ? `${url.hostname}/…/${tail}` : url.hostname
  } catch {
    return target.length > 48 ? `${target.slice(0, 45)}…` : target
  }
}

// The target as somewhere a browser can be *sent*, or null when it is not one.
//
// The label side of a target is already classified — targetRef names the resource
// it points at, shortTarget shortens what is left — and the href side has to gate
// on the same fact from one place. Rendered as `<a :href="target">` unconditionally,
// a target that is not an absolute URL becomes a *relative* link: a branch name, a
// taskdef whose target is prose, or the orchestrator's own `fleet` then resolves
// against whatever page the app is served from and lands on a 404 (the operator
// asked: "its target does link to a 404 currently").
//
// The scheme is checked rather than only the parse, because this value becomes an
// href and `new URL()` is happy with `mailto:` and `javascript:` too. Null is the
// ordinary answer for plenty of runs, so a caller renders the same words unlinked
// rather than hiding the target.
export function targetLink(target) {
  if (!target) return null
  let url
  try {
    url = new URL(target)
  } catch {
    return null
  }
  return url.protocol === 'http:' || url.protocol === 'https:' ? target : null
}

// The resource a task target names, and the word a row calls it. Same URLs as
// lmer_cli.cli's `_derive_repo_url_from_task_target` reads for a repo — this
// reads them for the number instead — and deliberately the same vocabulary: a
// Python function cannot be imported here, so tests/test_platform_web_runcard.py
// reads that function's indicator list and fails when a kind appears there and
// not in this map. That is as close to one grammar as the language boundary
// allows, and it means a new indicator arrives as a failing test.
//
// `work_items` is GitLab's newer URL form for an issue, so it says "issue": the
// row names the thing, not the route to it. Lookups are on a path *segment* (the
// path is split before anything is matched) for the reason cli.py gives — a
// project merely named `issues` is not a resource link.
const TARGET_KINDS = {
  merge_requests: { kind: 'mr', word: 'MR' },
  issues: { kind: 'issue', word: 'issue' },
  work_items: { kind: 'issue', word: 'issue' },
  pull: { kind: 'pr', word: 'PR' },
  // Accepted by the Python grammar and deliberately not refs: a list page or a
  // diff range names no single numbered resource, so there is nothing to put a
  // '#' in front of. Listed rather than omitted so a kind that shows up there
  // has to be classified here instead of silently reading as "not a ref".
  pulls: null,
  compare: null,
  commits: null,
  commit: null,
}

// `{ kind, number, label }` for a target that names one issue/PR/MR, else null.
// Null is a real answer — a target can be a bare repo, a compare range or prose
// — and the caller shows the shortened target then, never an empty slot where a
// number was promised.
export function targetRef(target) {
  if (!target) return null
  let path
  try {
    path = new URL(target).pathname
  } catch {
    return null
  }
  const parts = path.split('/').filter(Boolean)
  // GitLab carries the project path — subgroups and all — up to a '/-/'
  // separator and the resource after it; GitHub has no separator and puts the
  // resource straight under owner/repo.
  const dash = parts.indexOf('-')
  const rest = dash === -1 ? parts.slice(2) : parts.slice(dash + 1)
  const kind = TARGET_KINDS[rest[0]]
  if (!kind || !/^\d+$/.test(rest[1] || '')) return null
  return { kind: kind.kind, number: rest[1], label: `${kind.word} #${rest[1]}` }
}

// Missing launch facts stay silent; the harness's own defaults are not known here.
export function driverLabel(run) {
  return [run.harness, run.model, run.effort].filter(Boolean).join(' · ') || null
}

// The harness's own status line, as segments to draw (issue 248). One
// vocabulary for all three surfaces, because a `ctx 9%` that reads differently
// in the list and in the detail beside it is two facts to an operator.
//
// Order is the document's, and the document's order is the harness's: only it
// knows which of its usage windows matters most. `percent` is present only on
// the segments that are a proportion, and its absence is how a caller knows
// there is no meter to draw.
export function statusSegments(status, { details = false } = {}) {
  if (!status) return []
  if (status.harness === 'codex') return codexSegments(status).filter((each) => details || !each.detailOnly)
  const segments = []
  const context = proportion(status.context?.percent)
  if (context !== null) segments.push(segment('ctx', 'ctx', context))
  for (const window of status.limits || []) {
    const percent = proportion(window?.percent)
    if (percent === null) continue
    segments.push({
      ...segment(`limit:${window.key}`, window.label || window.key, percent),
      resets_at: window.resets_at || null,
    })
  }
  // Not a proportion and deliberately last: it is what the session is *set* to,
  // where everything before it is being spent.
  const level = status.effort?.level
  if (level) {
    segments.push({ key: 'effort', label: 'eff', value: level,
      text: `eff ${level}` })
  }
  return segments
}

function segment(key, label, percent) {
  return { key, label, percent, value: `${percent}%`,
    text: `${label} ${percent}%` }
}

// A percentage, or null for anything that is not one. Typed rather than
// coerced: `Number(null)` and `Number(false)` are both 0, and absence means
// "not reported" everywhere in this document — a fabricated `ctx 0%` is the one
// answer its shape exists to avoid.
function proportion(value) {
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

// Under a minute is "now" for a status line: claude re-renders on every change,
// so a fresher reading is one keystroke away and dating it would be noise.
const STATUS_FRESH_SECONDS = 60

// How long ago the reading was taken, and only once that is worth saying; null
// while fresh, so a caller renders nothing. The age is the daemon's
// `age_seconds` and not this browser's clock — see docs/SESSION-STATUS.md ("How
// the UI renders it") for that trade and for why a missing age still captions.
// On a failed poll App.vue keeps the last payload, so this caption freezes with
// the rest of it and the error banner is what says so.
export function statusAge(status, segments = statusSegments(status)) {
  if (!status) return null
  if (status.harness === 'codex') {
    if (!segments.length) return null
    const ages = segments.map((each) => each.age_seconds)
    if (ages.some((age) => typeof age !== 'number' || !Number.isFinite(age))) return 'age unknown'
    if (ages.some((age) => age < 0)) return 'clock ahead'
    const oldest = Math.max(...ages)
    return oldest < STATUS_FRESH_SECONDS ? null : `as of ${duration(oldest)} ago`
  }
  const seconds = status.age_seconds
  if (typeof seconds !== 'number' || !Number.isFinite(seconds)) {
    return 'age unknown'
  }
  if (seconds < STATUS_FRESH_SECONDS) return null
  return `as of ${duration(seconds)} ago`
}

function codexSegments(status) {
  const usage = status.codex
  if (!usage) return []
  const segments = []
  function add(key, label, value, reading, extra = {}) {
    const seconds = reading.age_seconds
    const sourceAge = typeof seconds !== 'number' || !Number.isFinite(seconds)
      ? 'age unknown' : seconds < 0 ? 'clock ahead'
        : seconds >= STATUS_FRESH_SECONDS ? `as of ${duration(seconds)} ago` : null
    const text = `${label} ${value}`
    segments.push({ key, label, value, text, sourceAge, age_seconds: seconds, updated: reading.updated,
      provenance: `${reading.scope || 'session metadata'}; ${reading.source}; thread ${usage.thread_id}; thread CLI ${usage.version || 'version unknown'}; model ${usage.runtime?.model || 'unknown'}`,
      ...extra })
  }
  const context = proportion(status.context?.percent)
  if (context !== null) add('ctx', 'ctx', `${context}%`, status.context, { percent: context })
  const tokens = usage.tokens
  if (tokens) {
    const breakdown = (value) => Object.entries(value || {}).map(([key, count]) => `${key}: ${count}`).join('; ')
    const count = (value) => Number.isSafeInteger(value) && value >= 0
    if (count(tokens.last?.total_tokens)) add('last-tokens', 'last response', `${tokens.last.total_tokens.toLocaleString('en-US')} tokens`, tokens,
      { detail: breakdown(tokens.last), detailOnly: true })
    if (count(tokens.total?.total_tokens)) add('total-tokens', 'thread total', `${tokens.total.total_tokens.toLocaleString('en-US')} tokens`, tokens,
      { detail: breakdown(tokens.total), detailOnly: true })
    if (count(tokens.context_window)) add('capacity', 'context capacity', `${tokens.context_window.toLocaleString('en-US')} tokens`, tokens, { detailOnly: true })
  }
  const account = usage.account
  if (account) {
    const buckets = [...new Set((account.limits || []).map((window) => window.bucket))]
    const main = 'main_bucket' in account ? account.main_bucket
      : buckets.includes('codex') ? 'codex' : buckets.length === 1 ? buckets[0] : null
    for (const window of account.limits || []) {
      const reported = proportion(window.percent)
      if (reported === null) continue
      const percent = Math.min(100, Math.max(0, reported))
      const minutes = window.minutes
      const period = window.period_label || (!Number.isSafeInteger(minutes) || minutes <= 0 ? 'window unknown'
        : minutes % 1440 === 0 ? `${minutes / 1440}d` : minutes % 60 === 0 ? `${minutes / 60}h` : `${minutes}m`)
      add(`account:${window.key}`, period, `${percent}%`, account,
        { percent, detailOnly: window.bucket !== main, detail: `account bucket ${window.bucket}: ${window.label}`, resets_at: window.resets_at, note: window.reset_passed ? 'reset passed; awaiting new snapshot' : null })
    }
  }
  const runtime = usage.runtime
  if (runtime?.model) add('model', 'model', runtime.model, runtime, { detailOnly: true })
  if (runtime?.effort) add('effort', 'eff', runtime.effort, runtime)
  return segments
}

// When a usage window comes back, phrased forwards. `duration()`'s thresholds,
// so this and every age beside it agree about when minutes become hours. Null
// for an absent, unparseable or already-passed reset: "resets in 0s" would be a
// countdown to something that already happened.
export function resetsLabel(iso, now = Date.now()) {
  if (!iso) return null
  const when = Date.parse(iso)
  if (Number.isNaN(when)) return null
  const seconds = (when - now) / 1000
  if (seconds <= 0) return null
  const span = duration(seconds)
  return span ? `resets in ${span}` : null
}

// `#12` for an issue or a GitHub pull, `!7` for a merge request, as the daemon labels them.
export function issueLabel(url) {
  const path = (url || '').replace(/[?#].*$/, '').replace(/\/+$/, '')
  const match = path.match(/\/-\/(issues|work_items|merge_requests)\/(\d+)$/) || path.match(/\/(issues|pull)\/(\d+)$/)
  if (!match) return url
  return `${match[1] === 'merge_requests' ? '!' : '#'}${match[2]}`
}
