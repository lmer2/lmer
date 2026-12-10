# Harness activity (schema 1)

What a live session's harness is doing right now: **working**, **waiting** (on an
approval or on input), **idle** at its prompt, or **unknown**. The platform shows
it on the run row, in the run drawer and as a chip above the assistant's input.

Liveness is a separate fact. A session can be up and idle, or up and waiting. The
container and the session lifecycle are shown elsewhere, and a session that is not
live carries no activity at all.

## How the value is made

Each harness integration reports its own signal, inside the container, to the
session's supervisor (`lmer-supervisor`). The supervisor turns that signal into
one normalised value and serves it on `/healthz` as `work`. The platform reads it
over the control plane it already uses for idle time
(`lmer_platform.session_io.session_activity`), re-validates it, and carries it to
both surfaces:

- **Run rows** (`GET /api/state`): `run.session.activity.work`.
- **The assistant** (`GET /api/assistant`): `activity.work`, read on each poll for
  the session the response names.

Nothing in this chain reads terminal text.

| Harness | Signal | Source name |
| --- | --- | --- |
| `claude` | lmer's Claude Code hooks (`hooks/activity.py`, wired in `agent-files/claude/settings.json`) | `claude-hooks` |
| `codex` | `thread.status` from the private app-server adapter, which already reads it every 5 s (`lmer_cli.codex_delivery`) | `codex-app-server` |
| `pi` | an lmer extension (`libexec/pi-activity.js`), loaded by `pi-runner.sh` with `-e` | `pi-extension` |
| drop-ins | the activity file below, if the harness writes it | its own |

A harness that reports nothing reads `unknown` (`not-reported`). So does a
session whose image predates this feature.

### Event mapping

**Claude**

| Event | State |
| --- | --- |
| `UserPromptSubmit`, `PreToolUse`, `PostToolUse` | working |
| `PreToolUse` on `AskUserQuestion` | waiting (input) |
| `Notification` `permission_prompt`, `worker_permission_prompt` | waiting (approval) |
| `Notification` `elicitation_dialog`, `elicitation_url_dialog` | waiting (input) |
| `Stop`, `Notification` `idle_prompt`, `SessionStart` | idle |
| `SessionStart` after a compaction (`source: "compact"`) | nothing written: auto-compaction fires mid-turn, and the turn goes on |

`UserPromptSubmit` and `SessionStart` always start a new period, even when the
file already says `working` (an interrupted turn leaves it so, because Esc fires
no hook). Tool events continue the period they find.

**pi**

| Event | State |
| --- | --- |
| `agent_start` | working |
| `ui_prompt_start` | waiting (input) |
| `ui_prompt_end` | working while a run is live, else idle |
| `agent_settled` | idle (pi's "will not continue" event; it fires on abort too) |
| `session_start`, `session_shutdown` | idle |

`agent_end` is not idle, because pi may still retry, compact or take a queued
message after it.

What has been exercised for pi: the real pi 1.5.0 TUI, against a local fake
OpenAI-compatible provider, loaded the extension with `-e` and wrote idle →
working (`agent_start`) → idle (`agent_settled`), including after an Esc abort;
and an lmer supervisor running that pi served those states on `/healthz`. What
has not: `ui_prompt_start` / `ui_prompt_end` in a live TUI (no extension UI
prompt was raised), the full `pi-runner.sh` chain inside a session image, and a
real provider credential. The `ui_prompt_*` rows above follow pi's extension
API documentation, not an observed run.

**Codex**

| `thread.status` | State |
| --- | --- |
| `active` | working |
| `active` with `waitingOnApproval` | waiting (approval) |
| `active` with `waitingOnUserInput` | waiting (input) |
| `idle` | idle |
| `systemError` | unknown (`harness-error`) |
| `notLoaded`, anything else | unknown (`not-reported`) |

Codex's status carries no start time, so a state is dated from when the adapter
first observed it, to the 5 s resolution of the observation. An observation is
dated from when its `thread/read` was sent: the thread was in the status it reported
at some moment between the send and the answer, and the send is the earliest that
moment can be. With a slow reply that dates a newly seen state up to the RPC's
duration too early. A state seen again
more than 15 s after the last successful observation starts a new period: it was
unseen long enough to have ended and begun again. Within 15 s the status last
seen stood throughout (see the stale bound below), failed reads or not, so the
period goes on.

## The value

```json
{
  "state": "working",
  "waiting_on": null,
  "seconds": 88.0,
  "source": "codex-app-server",
  "reason": null,
  "valid_for": 14.5
}
```

| Field | Meaning |
| --- | --- |
| `state` | `working`, `waiting`, `idle` or `unknown`. |
| `waiting_on` | `approval` or `input` when `state` is `waiting` and the harness said which; otherwise `null`. |
| `seconds` | How long the session has been in this state, measured in the container on `CLOCK_MONOTONIC`. It restarts for each new work period. `null` for `unknown`. |
| `source` | Which integration reported it. |
| `reason` | Set only for `unknown`: `not-reported`, `unreadable`, `unconfirmed`, `stale` or `harness-error`. |
| `valid_for` | For `working` and `waiting`: how many more seconds the supervisor would itself serve this state if nothing new arrived (no output, no write, no observation), rounded down. `null` when no staleness bound applies (a file-written `waiting`, or a file-written `working` the debounce is about to replace with a state the harness reported) and for `idle` and `unknown`. |

The platform treats anything it cannot vouch for as `unknown`: a state outside
the vocabulary, a reason outside it, or a `work` member that is missing. A
`seconds` or `valid_for` that is not a non-negative number of at most 30 days is
dropped, and `valid_for` passes on only with `working` or `waiting`. Nothing is cached:
every poll reads the current session's own value. Switching sessions,
reconnecting or rotating the assistant therefore cannot keep a previous session's
state.

## Honesty rules

### Stale bound

A harness-written `working` has no closing event the supervisor can rely on. An
Esc interrupt fires no Claude hook at all (measured on Claude Code 2.1.323: no
`Stop`, and no `idle_prompt` within 100 s), and a crashed writer writes nothing.
Such a claim therefore stands only until the terminal has been quiet for more
than `LMER_ACTIVITY_STALE_SECONDS` (N, default **60 s**), counted from the later
of the last output and the harness's last write (`updated`). Past that, or before
the terminal has drawn anything, it reads `unknown` (`unconfirmed`). The write
counts as a sign of life, so a hook that fires just before a long-idle TUI's
first redraw does not inherit the idle.

Expiry is a fact about what happened, not about when somebody asked. The
supervisor's output buffer records its finished output gaps longer than N
(`OutputBuffer.long_gaps`, the last 64), and the quiet stretch still running is
`idle_seconds`. When the history is full and its oldest gap began after
`updated`, the first gap may have been dropped. The claim has certainly expired
then, and it is dated from `updated` plus N, the earliest it could have. A claim expired in the first of these that, counted from
`updated`, ran past N, and it expired at that gap's start (or `updated`, if
later) plus N. That is exactly what a reader polling without pause would have
seen. So a claim that expired while nobody was polling is still expired, and
dated from that first gap, at the first read afterwards. That holds even if a
redraw (an attach, a resize, echoed keystrokes) came first, and however many
long gaps followed. A later gap never moves the date forward. Only a new write
from the harness revives the claim. Whatever the debounce holds, a `working` is
never served more than D past its expiry.

`waiting` and `idle` are not aged. A dialog is a still screen, and a waiting
session is the one the operator most needs to see.

This rests on a prediction rather than a promise: that the Claude and pi TUIs keep
redrawing (a spinner, an elapsed timer) while they work. On Claude Code 2.1.323 a
76 s foreground tool call drew output at least every 0.8 s. If a harness does go
silent for longer than the bound while it really is working, the indicator
under-claims and shows "Activity unknown" rather than "Working".

Codex's structured status is authoritative, but it is only as fresh as its last
observation. It reads `unknown` (`stale`) once the last *successful*
observation is older than 3 × the 5 s observation interval (15 s). A failed
attempt says nothing new about the thread, so within those 15 s the status last
seen stands, however often retries fail (every 0.5 s while input is pending).
Staleness is dated from that success, never from a retry.

A state the debounce is still showing is aged from the last observation that
reported it, not from the newest one. The adapter keeps, for its last 8 distinct
statuses, when each was last seen. So an `idle` seen late (after slow RPCs, or
after an outage nobody polled) gives an old "Working" no new budget: it is
served at most 15 s + D after the last observation that saw the thread active.

### Debounce

A new state is reported only once it has held for
`LMER_ACTIVITY_DEBOUNCE_SECONDS`, which defaults to **5 s**; `0` turns the
debounce off. Until then the supervisor keeps reporting the last stable state,
with that state's original `seconds`, so a blip neither flips the chip nor resets
its timer.

"Held for" is measured from the raw state's own start: the harness's `since`, the
moment the stale bound expired, or a Codex observed transition. A blip that comes
and goes between two polls never shows. A candidate whose start predates the
moment the shown state was adopted cannot have held since its start, because the
raw state at that moment was the shown one. It reappeared later, so it is timed
from when it was first read again, and that time is forgotten as soon as it
disappears. A return to an old document (`working` again after a stretch of
unreadable reads) therefore waits out the full hold, and a one-read blip in the
middle starts the wait again rather than flipping the chip back and forth.

The same state with a newer start is the harness beginning a new period: a prompt
after an interrupted turn, or a Codex thread seen again after an outage. The
reported value takes the new start, so the timer restarts whether or not somebody
was polling. The exception is a blip. If a different state the harness reported
was held back since the last read of the shown one, the newer start is that
blip's aftermath, and the timer carries on. A held-back `unknown` is not a blip:
it is the supervisor's own conclusion that the old claim lapsed. A blip that
nobody read leaves nothing to tell it apart from a new period, so the timer
restarts then too. The state never flips.

The rule applies to every transition, `unknown` included, with one deliberate
exception: an `unknown` that has no start time (`not-reported`, `unreadable`) is
shown at once. There is nothing to measure it from, and showing unknown is the
safe direction.

The supervisor's bounds are:

- a stale `working` reads `unknown` at most N + D (65 s by default) after the
  terminal's last output or the harness's last write, whichever is later;
- a Codex `working` or `waiting` reads `unknown` at most 15 s + D (20 s) after
  the last observation that reported it, however late or failed the next ones are.

Every `working` it serves says, in `valid_for`, how much of that bound is left.
Both surfaces poll every 10 s, and each read of the container has a 1 s budget.

### The chip across missed polls

A poll can come back without a reading: the platform's read of the container
timed out (`activity: null`). That is a missed poll, not a new state, so the
chip keeps the last reading for the same session, still ticking, instead of
flipping to unknown and back. The hold ends at the sooner of 35 s after the
reading arrived (three missed polls; `MAX_READING_AGE_MS`) and, for "Working" and
"Waiting", the reading's own `valid_for` (`readingLifetimeMs` in
`web/src/activity.js`). So a held "Working" never outlives the bound the
supervisor would have applied, however aged the reading already was when it
arrived. That moment has its own timer, so the chip changes at the deadline
itself, not at the next one-second tick of the elapsed label. After that the chip
shows "Activity unknown", and its tooltip says that no current reading arrived.
A reading for a different session is never held over, and neither is its timer.

### Worst case on screen

How long "Working" can stay on screen after the harness stopped working, with
the defaults (N = 60 s, D = 5 s, 10 s polls, 35 s page hold), each pinned by a
test that drives the real writer, the real reporter and every poll phase. Each
assumes every poll fails after the last "Working" arrives; with polls arriving
it ends sooner. Add the time the last poll took to arrive, at most the 1 s
container read plus the page's own request.

| Harness | Stopped by | Worst case | Made of | Pinned by |
| --- | --- | --- | --- | --- |
| claude | `Stop` (idle written) | 40 s | D, then the page hold | `test_worst_case_claude_after_a_stop_is_hold_plus_the_page_limit` |
| claude | Esc or a crash (nothing written) | **65 s** | N + D after the last output or write | `test_worst_case_claude_after_an_esc_is_stale_bound_plus_hold` |
| pi | `agent_settled` (an Esc included) | 40 s | D, then the page hold | `test_worst_case_pi_after_it_settles_is_hold_plus_the_page_limit` |
| pi | dying without settling | **65 s** | N + D after the last output or write | `test_worst_case_pi_when_it_never_settles_is_stale_bound_plus_hold` |
| codex | the thread going idle | **20 s** | 15 s + D after the last observation that saw it active, which was sent before the stop | `test_worst_case_codex_after_the_thread_goes_idle` |
| codex | going idle while each RPC takes 9.9 s | **20 s** | the same: the late `idle` gives no new budget | `test_worst_case_codex_with_slow_rpcs_is_still_the_bound_past_the_stop` |
| codex | going idle during an outage nobody polled | **20 s** | the same: the `idle` seen on recovery gives no new budget | `test_worst_case_codex_after_an_unpolled_outage_that_ends_in_idle` |
| codex | the adapter losing the thread | 20 s | 15 s + D after the last successful observation | `test_worst_case_codex_when_the_adapter_loses_the_thread` |

So the end-to-end worst case is 65 s for claude and pi and 20 s for codex.

### Known limits

- **Claude `Stop` with a blocking guard.** Claude runs all `Stop` hooks together.
  When another `Stop` hook (one of lmer's guards) blocks the stop, Claude carries
  on working, but this hook has already written idle. The next tool event writes
  working again. A text-only continuation can read as idle until it ends. That
  under-claims; it never over-claims.
- **Nested sessions.** Every `claude` in the container inherits
  `LMER_ACTIVITY_FILE`. So that a nested `claude -p` cannot mark its parent idle,
  the Claude hook writes only when the process that ran it is the supervisor's
  own child (the process whose parent is `LMER_SUPERVISOR_PID`), or a shell
  (`sh`, `bash`, `dash`) that child ran it through. This is a rule about position
  in the process tree, not about which binary runs. Claude's auto-updater can
  leave a nested `claude` on a different executable from the session's (seen in
  this container: the session on `versions/2.1.318`, `claude` on `PATH` resolving
  to `versions/2.1.323`). A nested harness always sits at least one process
  further down, so it fails closed whatever it runs. Measured live on Claude
  Code 2.1.323: the hook's parent is the session's `claude` itself, with no shell
  in between. Session ids are not used, because `/clear` and `/resume` change
  them in the same TUI. Where the ancestry cannot be read, nothing is written. The hook also
  stands down when `LMER_HARNESS` names another harness, and in fan-out children
  (`LMER_FANOUT_CHILD`). pi's extension removes `LMER_ACTIVITY_FILE` from its own
  environment as it loads, so nothing pi runs inherits it.
- **Esc on a dialog.** A Claude permission or question dialog dismissed with Esc
  fires no hook, and `waiting` is not aged, so it reads "Waiting" until the
  harness's next event.
- **An approved permission.** After a `permission_prompt` is approved, nothing
  fires until the tool's `PostToolUse`, so the chip reads "Waiting for approval"
  for the whole tool run (approving a 5-minute test run shows "Waiting for
  approval 5m"). That under-claims the work, and it never over-claims a wait the
  operator did not just see answered.
- **The hook never holds up the harness.** It waits at most 0.5 s for the
  writers' lock and otherwise drops that update, since the next event writes
  again. It opens the file descriptor-first, regular files only, capped at
  16 KiB. Each `settings.json` entry also sets a 5 s `timeout` as the last guard.
- **An lmer-signal ask.** While a session waits on an ask, its harness is running
  a tool and reads `working`. The open question is surfaced separately, on the
  run's attention and the question bell.

## The activity file (for drop-in harnesses)

The supervisor creates a fresh private directory per session and exports
`LMER_ACTIVITY_FILE` (a path ending in `activity.json`) to the harness. It does
this only when a control plane will read the file, and never for Codex, which
reports through its adapter. If the variable is unset, publish nothing. The
supervisor starts after the runner script, so read the variable inside the
harness process, not in the runner. Keep it from your harness's own child
processes if they could be harnesses too.

Write the whole document atomically (a temporary file in the same directory, then
rename), mode `0600`:

```json
{
  "schema": 1,
  "harness": "myharness",
  "source": "myharness-plugin",
  "state": "working",
  "waiting_on": null,
  "since": 3274838.86,
  "updated": 3274841.40
}
```

| Field | Required | Meaning |
| --- | --- | --- |
| `schema` | yes | `1`. A later version is read as `unknown` (`unreadable`). |
| `state` | yes | `working`, `waiting` or `idle`. Never `unknown`: only the supervisor concludes that. |
| `since` | yes | When this state began, in `CLOCK_MONOTONIC` seconds: Python's `time.monotonic()`, or `Number(process.hrtime.bigint()) / 1e9` in Node. Keep it unchanged while the state repeats, and reset it on every transition. A value more than 1 s ahead of the supervisor's clock is unreadable. |
| `waiting_on` | no | `approval` or `input`, with `waiting`. |
| `source` / `harness` | no | Names shown as the source, up to 32 characters. |
| `updated` | no | When this write happened, on the same clock. Rewrite it on every event: the stale bound counts quiet from the later of the last output and `updated`, so a fresh write renews a `working` claim and nothing else does. Missing, earlier than `since` or in the future, it is taken to be `since`. |

The supervisor opens the file with `O_NOFOLLOW | O_NONBLOCK`, reads regular files
only, and caps it at 16 KiB. Anything else reads `unknown` (`unreadable`), and so
does any failure while building the value: `/healthz` never fails because of it.

## Queued messages

`/healthz` also reports `queued` beside `work`: `true` while the harness's screen
shows a message waiting in its queue behind the running turn, `false` when it
does not, and `null` where that cannot be seen (agy, which shows no queued line;
codex, pi, an unknown harness, an older image). The platform passes it on in the session's activity reading as a
boolean or `null`, and treats anything else as `null`. It is what
`lmer-ctl send-now` acts on: [SEND-NOW.md](./SEND-NOW.md).

Beside it, `background_shells` counts the shells claude's footer shows running
in the background, `0` when the footer shows no count, and `null` where that
cannot be seen (any other harness, or no composer frame on screen). `0` is not
proof that nothing runs: a transient footer line can cover the count (Claude's
`Press Ctrl-C again` does), and a reworded count reads `0` too. Claude's turn can end while such a
shell runs, for example after a send-now moved a running command there; its
hooks then report `idle` while the command is still going. So `work: idle` with
`background_shells` above 0 is not finished. The platform passes it on as a
non-negative integer or `null`.

## How the UI renders it

There is one component, `web/src/components/ActivityChip.vue`, a small Vuetify
`v-chip`, with its view rules in `web/src/activity.js`. Its labels are "Working
1m 28s", "Waiting for approval", "Waiting for input", "Idle 4m" and "Activity
unknown". Each label carries an icon and words, so the chip reads without colour.
It stays neutral like the status strip, because colour in this UI is urgency.
The unknown chip's tooltip says why.

Between polls, the elapsed time ticks forward on the browser's monotonic clock
from the moment the reading arrived. It restarts whenever the session, the state
or the reading changes.

The chip appears in three places:

- on the assistant composer's send row, beside send, through `Chat.vue`'s
  `composer-status` slot, while the assistant runs;
- in the run row's facts line, for live sessions, after the run's own status chip;
- in the run drawer's session card, for live sessions.

The older "idle 23m" text, the time since the terminal last drew output, is shown on
the row and in the drawer only where there is no chip or the chip reads "Activity
unknown". Beside a chip that names a state it would be a second idle measurement.

It truncates instead of wrapping at narrow width: words alone end in an ellipsis, and a label with a duration drops the words that do not fit whole, so the duration is never cut to a shorter number.

The fleet mood (`web/src/ratchet.js`) and the stall attention do not read this
value.
