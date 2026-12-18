# Send now: delivering a message to a busy harness (issue #783)

A message sent to a session whose harness is mid-turn is typed into its input
box and then waits there, in the harness's own queue, until the turn ends. A long
tool call can hold it for minutes. Some harnesses have a key that delivers a
queued message at once. Send-now is how the operator, or Ratchet with `steer`,
asks the session's supervisor to press it.

lmer presses that key only while the harness's own "queued" hint is on screen.
The supervisor keeps a model of what the terminal shows (a
[pyte](https://github.com/selectel/pyte) screen fed with the session's output),
so the decision is made from what a person watching the terminal would see. When
lmer cannot see the hint, it refuses and says why; it never presses blind.

## The two forms

| Command | Route | What it does |
| --- | --- | --- |
| `lmer-ctl send <session> <text> --now` | `POST /api/sessions/{id}/comms` with `now: true` | Sends a message and asks for it to be delivered at once. The message is delivered either way. The reply's `send_now: {"accepted": true}` says only that the supervisor took the request; whether anything was pressed comes back as a note (below). |
| `lmer-ctl send-now <session>` | `POST /api/sessions/{id}/send-now` | Delivers a message that is already queued. `200` with `pressed: true` when the key was pressed; `409` with `code: send_now_refused` and a `reason` when it was not. |

Neither is ever the default: a plain `lmer-ctl send` presses nothing. One harness
behaves differently by default all the same: lmer sets agy to send immediately
(below), so a plain send to a busy agy session joins its running turn.

`--now` is refused with `--no-newline` (keystrokes, not a message), and with
`--ref` or `--generation`, because send-now does not reach a peer project's
session. `now` is accepted only on `kind: message`.

## Who may use it

Send-now steers a running turn, so it follows the scope rules for steering:

- The **operator** credential may always use it.
- **Ratchet** needs `steer` on the worker. Without it, both routes answer `403`
  naming the grant, and nothing is sent. Ratchet's own session does not need it.
- A **connector** credential (Slack, Matrix) gets `403`.
- Inside the session, the supervisor accepts send-now only from the control
  credential. The session's own credential gets `403`, and it cannot stamp
  `meta.send_now` on a record either (the key is reserved; [COMMS.md](./COMMS.md) §1).

`POST /api/sessions/{id}/send-now` counts as the operator's `send_now` action
for time tracking. A refused one (`409`) pressed nothing, so it is not counted
and starts no timer.

Inside a conversation request, each route call is a request action, keyed on
the route and its body. A refusal ends that action `refused`, so the next
send-now in the same request reaches the supervisor again. That covers every
case that pressed nothing: the supervisor refused, the image has no route, the
worker has exited or has no control plane, and a `--now` to a session with no
message bus. A timeout leaves the action uncertain, because lmer cannot know
whether the key was pressed. `/send-now` has an
empty body, though, so once one has pressed, another in the same request
**replays** the first reply (`pressed: true`) and presses nothing. That is the
request's protection against a retried call pressing twice. To deliver a later
message at once within the same request, send that message with `--now`.

## Per harness

| Harness | Mode | Key | Hint that must be on screen | Source |
| --- | --- | --- | --- | --- |
| `claude` | press a key for a queued message | `ctrl+x ctrl+s` (`\x18\x13`) | a row that is `⎿  Queued · ctrl+x ctrl+s to send now` (any indent), and a composer row that is exactly `❯ Press up to edit queued messages` from column 0, between two full-width rules at the bottom | Claude Code 2.1.337, probed on a live session |
| `agy` | submit a new message with its own key | Alt-M (`\x1bm`) | `to send immediately)` at the end of the footer (the last row with text) | agy 1.5.26 release notes and UI strings in its binary; not probed live |
| `codex` | refuse | — | — | [CODEX-DELIVERY.md](./CODEX-DELIVERY.md) |
| `pi` | refuse | — | — | pi 1.8.0 `docs/usage.md` |
| a user harness | its base's | — | — | below |
| any other | refuse | — | — | — |

The table is `SEND_NOW_PROFILES` in `lmer_cli.harness`. Its hints are
observations of each harness's screen, not an interface the harness promises. If
a release rewords one, send-now refuses until the table is updated.

**Claude.** Claude Code draws its whole screen (the alternate screen), so a queued
message's line sits directly under the message, and which row that is depends on
how long the transcript is. A worker can also print the hint text: it may cat
this file, grep for the strings, or quote them in a dialog. Output can even form
the queued row itself: `echo` the hint text and Claude shows it as a tool result,
`  ⎿  Queued · …`. So the queued row alone never counts.

The guard is the composer row. Claude draws it at the foot of the screen, between
two rules of `─` that run the full width from column 0, and the row starts at
column 0 with `❯`. The rows are matched as drawn, without trimming the left.
Dialog rows and composer continuation lines are indented, so a dialog that
quotes the frame, or text typed in the composer, does not form it. Claude shows
the placeholder only while something is queued and the composer is empty.

Reporting a queue and pressing the key are judged differently:
- **Queued, as reported** (`/healthz`, the watch after a send, the notes): the
  queued row is shown, and the composer is not an empty `❯`. It may show the
  placeholder, hold typed text, or be replaced by a dialog. An echoed queued row
  above an empty composer is not a queue.
- **May press**: the composer row is the placeholder itself. With text typed or
  a dialog up, the key could act on something else, so lmer refuses and says the
  message is still queued.

Measured on 2.1.337, the key delivers the queued message at once. A foreground
Bash call that was running moves to the background and is not killed. That is
Claude's own behaviour for the key, seen on every press measured so far (each
with a foreground Bash call running; other tools were not measured). Claude then
answers the message, and its turn can **end while the shell still runs**: it
shows `done · 1 shell still running`, and the footer under the composer keeps
`1 shell` until the shell ends. Claude's hooks report the ended turn, so the
session reads `work: idle` while its command is still going. lmer reads the
footer's count: `/healthz` and `lmer-ctl status` report `background_shells`
(below), and the note after a press says when a shell is running. **A session
with `background_shells` above 0 is not finished**, whatever `work` says. lmer
does not turn that into `working`: a shell a worker backgrounds on purpose (a
dev server, a watcher) would then keep the session reading busy for its whole
life.

The key releases the **whole** queue, not one message. That includes anything
the operator typed at the terminal and left queued, and anything another sender
queued.

Under a permission dialog the key does nothing to the dialog. Two guards keep it
from being pressed there:
- lmer refuses while the harness reports `waiting`;
- a dialog replaces the composer, so the placeholder row is gone and the screen
  does not read as queued.

A session that reports no activity (`not-reported`) has only the second guard.

**agy.** agy has no key for a message already in its queue. Its Alt-M submits a
new message with the opposite of the `queuedMessages` setting, and agy offers it
in a hint while that would send immediately. So `send --now` submits with Alt-M
when the hint ends its footer, and with Enter otherwise. lmer's agy runner sets
`queuedMessages` to `send-immediately` when the host's settings leave it unset,
so with lmer's defaults Enter already joins the running turn, read after the
agent's current step; that applies to every message, not only `--now`. The
footer is read under the PTY write lock after the text is typed, just before the
key is written, so the key matches what agy shows at that moment. A host setting
(`queue`, or an explicit `null`) is kept. Since Alt-M does the opposite of the
setting, its hint can show only when the setting is not `send-immediately`: with
lmer's default, a `--now` to agy always goes in with Enter, and the Alt-M path is
reached only with a host setting of `queue`. The note on a `--now` to agy says only
what lmer observed: whether the footer offered the key. A bare `lmer-ctl send-now`
to agy answers: `agy has no key for a message already queued; send it again with
--now`.

**User harnesses.** A user harness ([HARNESSES.md](./HARNESSES.md)) built on
claude or agy uses that harness's profile: the one its `harness.json` names in
`send_now` (`"send_now": "agy"`), else the one whose binary it runs
(`"binary": "agy"`). Only `claude` and `agy` can be a base: codex's and pi's
refusals describe lmer's handling of those harnesses by name, which a user
harness does not get. The notes use the user harness's own name. A user harness
on agy gets lmer's `queuedMessages` default only if its own runner provisions it.

**Codex.** lmer already delivers every Codex message as native steering
(`turn/start` steers a running turn; [CODEX-DELIVERY.md](./CODEX-DELIVERY.md)).
There is nothing to press. The reason given is `not needed: lmer already delivers
Codex messages as native steering; a steer is taken when the running tool call
returns`.

**pi.** Enter already steers. The reason given is `no send-now in pi: Enter
already steers, and the message is taken when the current response and its tool
calls finish`.

## When lmer refuses to press

`POST …/send-now` answers `409` with one of these reasons:

- the harness's own reason from the table above (codex, pi, agy, unknown harnesses);
- `nothing queued on screen: claude is not showing a queued message` (the queued
  row is gone);
- `the queued line is showing, but the composer is not showing the queued
  placeholder (text typed at the terminal, or a dialog up), so the key could act
  on something else`;
- `the harness is waiting on <approval|input|a prompt>: a dialog or question is up`.
  This comes from the undebounced activity reading, so a dialog that opened a
  moment ago counts, and an activity file that cannot be read counts as waiting.
  A harness that writes none (`not-reported`) is still guarded by the composer
  row: a dialog replaces it, so the answer is "nothing queued on screen". On
  claude, `not-reported` happens only without lmer's hooks, and the key was
  measured to leave a dialog unanswered rather than act on it;
- `screen state unknown: lmer cannot see whether a message is queued`. The
  screen model is behind, it overflowed, or pyte is not installed. pyte is
  missing only when new code runs on an older venv; a warning
  (`send_now_screen_unavailable`) is logged when that happens. An older image
  has no route at all (below).

An image too old to have the route answers `409` saying the image is too old for
send-now. A `send --now` to such an image is delivered as a plain send, and the
reply's `send_now` says so: `{"accepted": false, "reason": "...image is too old for
send-now; delivered as a plain send"}`. `accepted: true` means only that the
supervisor took the request, never that the message went in at once: for codex,
pi, agy with Enter, or a claude message taken before the key was needed, nothing
is pressed. The note says what happened (`send_now_outcome.pressed`). A session with no message bus at all
refuses `--now` before sending anything.

The check and the key press happen under the PTY write lock, so nothing typed in
between can change what the key acts on. After a press, lmer watches up to 5
seconds for the queued line to go and reports `released`: `true` when it went,
`false` when it was still showing, `null` when the screen could not be read
afterwards. It also reports `background_shells`, the footer's count of shells
running in the background then (below).

## The queued note

Ratchet needs to know when one of its messages is waiting, so it can decide
whether to send it now. After a message from Ratchet is typed in, the supervisor
watches the screen for up to 10 seconds on a thread of its own, never inside the
request that posted it. If the harness shows the message queued, one note goes on
the session's bus:

```text
Your message <id> is queued in claude behind the running turn. lmer-ctl send-now <session> delivers it now.
```

A `send --now` gets one note too, saying what happened:
- sent now;
- refused, with the reason;
- not queued, because the harness took it at once;
- taken by the harness before the key was needed (the queued row was gone when
  lmer went to press);
- still queued and not pressed, because the composer was not showing the
  placeholder (`queued_in_harness: true`);
- not sent now because the screen could not be read at the end of the watch;
- the key could not be written;
- after a press, when the footer shows shells running in the background, that
  the turn can end while they run;
- for agy, which key submitted it: Alt-M because the footer offered it, Enter
  because it did not, or Enter because lmer got no reading of the screen.

Each note states what lmer saw on screen, nothing more.

Each note is a `kind: note` record on the `platform` channel with
`meta.regarding` (the message id) and `meta.send_now_outcome`. Its `source.ref`
is `send-now:<message id>`, so a message never gets two. It carries
`off_thread`, so Slack and Matrix threads do not show it. `meta.for_assistant`
is `true` only on a note about one of Ratchet's own messages, and only those
notes go to Ratchet's feed. A note about the operator's own `--now` stays on the
session's bus as that message's record.

## Status

`/healthz` on the supervisor reports `queued`: `true` while the screen shows a
message queued (as reported, above), `false` when it does not, `null` where that cannot be known
(agy, which shows no queued line; codex, pi, an unknown harness, a screen model
that is behind, or an older image). The platform carries it in a session's activity reading beside `work`
([SESSION-ACTIVITY.md](./SESSION-ACTIVITY.md)).

It also reports `background_shells`: how many shells Claude's footer shows
running in the background (`1 shell`, one ` · `-separated part of a row below
the composer frame, where transcript text does not reach), `0` when the frame is
there and shows no count, and `null` where that cannot be known (no frame, as under
a dialog, or any harness but claude). It counts every background shell, the ones
a send-now moved there and the ones the worker started itself. Only `1 shell`
was measured; the plural is assumed to read `2 shells`. `0` means only that the
footer shows no count, not that nothing runs: in the recording, a transient
`Press Ctrl-C again` line covers the count while the shell still runs, and a
reworded count in a later Claude would read `0` too.

## Cost

The screen model costs every supervisor whose harness has a send-now key
(`claude`, `agy`). It is not built for `codex`, `pi` or any other harness.
Measured on one 31-minute Claude session (1.5 MB of output):

- parsing took 1.9 to 3.2 s of CPU in total, about 0.5 to 0.8 MB/s;
- about 10 MB more memory per supervisor;
- about 0.3 ms to check the screen for a hint.

Parsing runs on its own thread, fed through a bounded queue. The output loop
never waits on it: if parsing falls 256 chunks (about 1 MB) behind, the screen is
marked unknown and send-now refuses until the harness clears the whole screen in
output sent after the overflow. That may not come: Claude Code clears its screen
at start and otherwise redraws in place, so after an overflow a claude session can
refuse send-now and report `queued: null` for the rest of its life. A warning is
logged when it happens. A `--now` whose screen is not readable when the watch
ends is reported as refused with that reason, never as taken at once. Checks are made only when asked (a send-now, a `/healthz` poll, the 10 s
watch after a message from Ratchet), never on a timer.
