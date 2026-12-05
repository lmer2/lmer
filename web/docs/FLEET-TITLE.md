# Fleet state in the browser title

The title uses the same fleet response as the listing:

| State | Title |
| --- | --- |
| The fleet read failed or has not succeeded yet | ⚠ offline — lmer |
| Something waits on the operator | ⏳ waiting — lmer |
| Nothing waits on the operator and the live total is nonzero | ▶ working — lmer |
| Nothing waits on the operator and no live sessions | · idle — lmer |

Waiting takes priority over working. The next successful fleet poll clears the
offline state. Unrelated action errors do not mark the daemon offline. Identical
poll results do not rewrite the title.

## What waits on the operator

The daemon decides, once, in `lmer_platform.inventory.NOT_WAITING_REASONS`
(#755). Each attention entry in `GET /api/state` carries `waits_on_operator`,
and `totals.waiting` counts the entries where it is true; `totals.attention`
still counts every entry.

- Waiting: an open question (`question`, `live_question`), a review stop
  (`yield`), `critical_error`, `crashed`, `unreadable`, and the reserved
  `feedback`, `cap_reached` and `slot_contention`.
- Not waiting: `stalled` ("stopped responding") and `stuck_teardown`. They
  describe the run. The assistant still gets their digest, and the row keeps its
  label in the ordinary list, but they stay out of the title, every "need you"
  count and the Matrix room.
- The exception: a `stalled` run whose harness reports it waiting on a prompt
  (`activity.work.state` is `waiting`, `waiting_on` is `approval` or `input`)
  waits on the operator once the one-hour stall backstop has fired. A permission
  or input dialog produces no output, so the backstop is its only route to the
  operator; the note then says what the harness is waiting on. Before the
  backstop, and for a harness reporting `idle` or nothing, it does not count.

Known limits:

- After Esc on a Claude prompt, no hook fires and a file-written `waiting` is
  never aged (`docs/SESSION-ACTIVITY.md`). Once the hour has passed, the run
  stays flagged as waiting, and the Matrix room is reminded every
  `remind_seconds`, until the session prints again or is ended. Choosing "No"
  on a permission dialog likely behaves the same; that is unmeasured.
- The Claude path relies on `Notification` `idle_prompt` (mapped to `idle`) not
  firing while a dialog is open. Claude Code documents it as "Claude finished
  responding about 60 seconds ago", which a pending dialog is not, but that has
  not been measured with a dialog open. Codex readings come from its thread
  status and need no such assumption.

A daemon older than the bundle sends neither field; the title then counts every
attention entry, as before.
