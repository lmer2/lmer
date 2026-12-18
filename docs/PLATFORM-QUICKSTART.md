# Platform quickstart

For named workspaces, project-bound routing, capacity and General migration, see
[Projects](PROJECTS.md).

Get the lmer platform — the web control plane for a fleet of lmer sessions,
with its supervising assistant ("Ratchet") — running on a host in a few
minutes. The full reference for a container deploy is
[PLATFORM-CONTAINER.md](./PLATFORM-CONTAINER.md); this page is the short path.

## Install and first run

```bash
uv tool install lmer
lmer platform run
```

The package from PyPI carries the web UI, built at release time from the same
commit as the daemon, so nothing else is needed: no clone, no Node, no
`setup-ui`. To update:

```bash
uv tool upgrade lmer
# then restart `lmer platform run`
```

**From a checkout (development).** A checkout install carries no prebuilt UI;
`setup-ui` builds one from `web/`:

```bash
git pull
uv tool install --force --from . lmer   # a copied install is not updated by git pull
lmer platform setup-ui                  # once per update, from the checkout
lmer platform run
```

`setup-ui` builds the web UI and installs it into the platform's state
directory (`~/.lmer/platform/`), so `lmer platform run` afterwards works from
any directory. Re-run it after every update — `npm run build` alone does not
refresh what the daemon serves.

**Which UI is served.** The first of these that holds an `index.html` wins,
and the daemon's startup line names it (`Control UI: <dir> (from <source>)`):

1. `LMER_PLATFORM_UI_DIST`, an explicit directory (the platform container
   image sets it) — source `environment`;
2. the UI inside the installed package — source `package`;
3. `~/.lmer/platform/ui`, from `setup-ui` — source `setup-ui`;
4. `web/dist` in a checkout — source `checkout`.

So after `uv tool upgrade lmer`, a UI an earlier `setup-ui` left in the state
directory is not served in place of the new one. On an install that carries
its own UI, `setup-ui` builds nothing and says so.

**Restart the daemon after an update, too.** The daemon reads the UI bundle from
disk on every page load, but its routes are fixed when it starts. A daemon left
running across an update serves the new page without that page's newer routes,
so new controls fail with "Not Found". `GET /api/health` reports this as
`ui.stale: true` (the bundle on disk differs, by content, from the one there at
startup). The page then shows a banner asking for a restart, and shows the same
banner for a daemon too old to report `ui` at all. A daemon started before any
bundle existed has nothing to compare against and never reports stale. If the
bundle is there but cannot be read at startup (for example, `setup-ui` is
swapping it in at that moment), the daemon logs
`platform_ui_fingerprint_unavailable` and uses the first bundle a health check
reads as its baseline. `ui.stale: false` only means the bundle has not changed
since the daemon took its baseline (at startup, or at the first readable health
check). It does not prove that the page and the daemon come from the same
version.

By default the daemon binds loopback (`127.0.0.1:8600`). Open the printed URL
in a browser; it prompts for credentials — any username, and the shared secret
as the password:

```bash
lmer platform secret     # prints it
```

## Reaching it from another machine

Two options.

**Bind an interface directly** (plain HTTP, trusted networks only):

```bash
lmer platform run --bind 0.0.0.0 --port 8180
```

The ports in these examples (`8180` here and below, `7180` behind the proxy)
are arbitrary choices, not defaults — they are deliberately distinct from
`8600` so it is obvious which side of the proxy each number belongs to.

**Front it with a reverse proxy** (TLS, the recommended shape). Bind the
daemon to loopback and put nginx in front. The one thing that always gets
missed: the terminal runs over a WebSocket, and nginx forwards upgrades only
when told to — and its default `proxy_read_timeout` of 60s (or lower) will cut
a quiet terminal socket on a rhythm.

```nginx
# http{} context (top of a conf.d file, above the server block):
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

server {
    listen 8180 ssl;
    server_name example.host;
    ssl_certificate     /etc/letsencrypt/live/example.host/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/example.host/privkey.pem;
    ssl_protocols TLSv1.2 TLSv1.3;

    location / {
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;
        proxy_set_header Host $http_host;
        proxy_set_header X-Real-IP $remote_addr;

        # WebSocket upgrade (the terminal) — all three lines required
        proxy_http_version 1.1;
        proxy_set_header Upgrade $http_upgrade;
        proxy_set_header Connection $connection_upgrade;

        # terminal sockets are long-lived and mostly quiet
        proxy_read_timeout 1h;
        proxy_send_timeout 1h;

        proxy_pass http://127.0.0.1:7180/;
    }
}
```

Then start the daemon on the proxied port, and tell it the address its
*containers* should use — sessions it spawns (the assistant in particular)
reach the API from inside containers, where the host's loopback does not
exist:

```bash
LMER_PLATFORM_CONTAINER_URL=https://example.host:8180 \
    lmer platform run --bind 127.0.0.1 --port 7180
```

Without the variable, a loopback or wildcard bind resolves through Podman's
`host.containers.internal` alias; behind a reverse proxy or loopback-only
tunnel it cannot reach the external endpoint, so set the variable explicitly.

**Gotcha:** sessions capture the container URL at *spawn time*. If you change
it — moving behind a proxy, changing ports — a surviving assistant from the
previous daemon keeps calling the old address forever. Restart it from its
drawer (the restart button), or:

```bash
curl -X POST -H "Authorization: Bearer $(lmer platform secret)" \
    http://127.0.0.1:7180/api/assistant/rotate
```

Standing orders, the handover note, and the visible conversation survive a
restart. The replacement assistant starts with a fresh model context and can
consult relevant prior exchanges when context is missing.

## Using it

- **Fleet view** — every run this platform tracks, attention first. The row
  with the orange border and the face is Ratchet itself; its expression is the
  fleet's mood (hover or tap it for the reason). `chat` on that
  row (or the face in the app bar) opens its drawer.
- **App bar** — the project picker on the left, Ratchet's badge (face and mood)
  in the centre, and the actions (fleet view, rescan, `run`, width, colour
  scheme, settings) on the right. On a phone the bar shows the face alone, and the
  mood text sits in the row below, beside the picker. In the sidebar each
  project's Ratchet row wears that project's face, and the foot of the run list
  names the platform and the lmer version the daemon is running, read once at
  start (`GET /api/state` → `config.version`).
- **Spawn a run** — the `run` button. Taskdef + target, optionally a preset,
  a fan-out roster (`--agents`), a title. A plain clone URL is a complete target
  by itself: the platform derives the run identity from it, records that
  repository, tracks the run, and keeps the title without requiring the repo-URL
  field to repeat the same value. GitLab/GitHub web routes and generic web-page
  URLs are not treated as repository evidence; use the repo-URL field when an
  HTTP clone URL is not recognisable as a forge root or does not end in `.git`.
- **Answer a question** — a run stopped on a question shows a reply box.
  Answering a *stopped* run starts a fresh session with the answer attached;
  replying to a *live* one is delivered into the waiting session.
- **Schema-2 runs are keyed by uid** — on a schema-2 work repo every launch is
  a record of its own, so the platform mints the launch's execution uid before
  the container starts (it passes `lmer --launch-uid`) and keys the run
  `host/project/<uid>`; the slug is only the group label every launch of it
  shares. A schema-1 run keeps its `host/project/<slug>` key. The `uid` comes
  back in the spawn reply's `run` and in the resume and answer replies' `run`
  and `started`, fleet rows carry it, and every run-keyed route (`adopt`,
  `forget`, `meta`, `relations`, `answer`, `resume`, `files`) takes `uid`
  beside `{host, project, slug}` (body or `?uid=`). `lmer-ctl`'s
  `host/project/<key>` argument reads a 32-hex last segment as a uid.
  Resuming or answering such a run starts a fresh execution with the old
  record as read-only context: a new row of its own, while the source keeps
  the state it stopped in.
- **A second session on a project is a warning, not a 409** — on schema 2 a
  second chat (or a second continuation of one record) is a separate record,
  so nothing refuses it. The spawn, resume and answer replies' `warning`
  carries a concurrency note instead, `N live session(s) already on
  host/project [for <target>]: <session ids>`, narrowed to the same work item
  when the target is one; the UI shows it. Detected and said, never enforced.
  A schema-1 run is still one run, one session.
- **Target-less schema-2 records resume** — a schema-2 record with an empty
  target, a document (reference) URL, or an `other` URL (one that is not a
  repository, a work item or a known thread) can be resumed and answered: the
  launch names its repository with `--repo`, from the request's `repo_url` or
  else the clone URL recorded for the run. With neither, the call is refused
  `repo_url_required` and asks for one; the platform will not invent a URL. A
  schema-1 record with no target is still refused. A record whose target is a
  bare repository URL resumes on `--repo` too, with that URL dropped as the
  positional; it lands in the same run, whose slug is the taskdef either way.
- **Wind down vs exit** — wind down asks the agent to wrap up and end itself;
  exit ends it now. Both under the run's detail view.
- **Finished but still live** — a run whose `state.yaml` records a terminal
  status (`complete`/`archived`) reads `complete` even while its session is still
  up. The run's own record is a deliberate act by `work state set`, and a session
  sitting at its prompt afterwards can still add artifacts; reporting it as
  `running` kept a finished run drawing check-ins for hours (#308). The row keeps
  reporting the live session, so "complete, session still up" is distinguishable
  from a run that is still working.
- **Wound down, not crashed** — a dead session's leftover registry entry is
  normally the only evidence that something died, so the fleet reads it as a
  crash. The exception is an ending the operator asked for: a wind-down leaves a
  record on the entry and then ends exactly as asked, with no reaper to clear it,
  and such a row reads `dormant` with no attention badge (#324). Two facts decide
  it, not one — the recorded request, *and* the absence of a bad exit a watcher
  saw. A session wound down at 09:00 and OOM-killed at 09:04 is still a crash,
  and the detail view names the status that watcher saw. Where nobody watched (a
  re-attached session, or one `lmer platform spawn` started) there is no such
  record either way, which is the case the wind-down mark is allowed to speak
  for. A corrupt or truncated `exited` record counts as a bad exit rather than as
  none: mislabelling a wound-down run costs a badge an operator can dismiss,
  while the other direction retires a death nobody is ever told about. The
  daemon's sweep clears these entries, since the UI's "clear crashed sessions"
  card only renders on a crashed row.
- **Ratchet** — the supervising assistant. It hears attention changes and
  session milestones (`lmer-signal`), can spawn/answer/wind-down runs on
  request, and keeps operator-taught standing orders across restarts. Teach it
  rules in plain chat ("spawn reviewers with preset X"); restart it from the
  drawer when needed. Its [conversation history](./ASSISTANT-HISTORY.md)
  remains available across rotations, reloads, and daemon restarts.
  The drawer's one compact toolbar, on a neutral surface a shade darker than the
  pane, holds the Slack and matrix icons, restart, stop, project settings,
  standing orders (a menu of [temporary standing orders](#temporary-standing-orders),
  whose last entry opens project settings with **Standing instructions**
  expanded), the count of loaded messages, earlier messages, and close. Hover, tap
  or focus the robot icon for the incarnation's generation and how long ago it
  started; a tap elsewhere puts it away. The
  conversation fills the window's height at every size, from a phone to a 4K
  screen. **Standing instructions** in project settings shows when the orders
  last changed, says when there are none, and reminds you that they are usually
  set by telling Ratchet in chat, which confirms the wording before storing them.
- **Run references in chat** — the assistant writes a run's name as a link whose
  href is `lmer://run/<host>/<project>/<slug>` (`<uid>` in place of the slug
  for a schema-2 run), and tapping it opens that run's view. Details worth
  knowing:
  - It is an **in-app dispatch, not navigation**: no history entry, no URL to
    paste or bookmark, nothing that survives a reload. Run views are deliberately
    not browser-addressable (issue #241).
  - A reference **can only select a view**. The grammar carries three key
    segments and nothing else — no verb, no payload, no URL to navigate to — and
    only that exact shape is rendered as a link at all: `lmer://run/…?spawn=1`
    and any other `lmer:` URL come out as plain text.
  - A reference to a run this platform does not track opens nothing and says so,
    naming the key. Adopt the run and the same reference becomes a switch.
  - A left or middle click is handled in-app; a context-menu "open link in new
    tab" is not an event the page can cancel, so it hands the href to the OS,
    where nothing is registered for it.
  - **On the way to Slack** the reference is reduced to its visible label before
    posting, because Slack's own link syntax is different (`<url|label>`) and
    CommonMark links render there as raw characters. The reduction is a text
    substitution, not a markdown parse: it does not know what a code span is, so
    a reference written *as an example* is reduced too. An escaped `\[` is left
    alone, as is a label containing brackets.
  - **One grammar, two languages.** The key and the reference are spelled by
    `src/lmer_cli/runref.py` and `web/src/runref.js`, with one corpus run
    through both by `tests/test_runref_grammar.py`. Splitting a key is
    deliberately permissive (an argument the daemon should refuse by name),
    matching a reference deliberately anchored (it decides whether a link is
    live).
  - Web-only: it reaches you after a bundle build and a UI image roll.
- **A narrower app** — the toggle in the app bar holds the whole app — the bar, the
  run list, the content and Ratchet's drawer — in a 1620px band in the middle of
  the screen instead of spreading it across a wide window. It is the effect of
  narrowing the browser, for a window that has other tabs in it. Offered on a desktop
  only (below the band's own width it does nothing) and remembered between loads.
  Uber lmer stays where it always is, in the right-hand drawer — and with the band
  on it comes up open, because the band's width is the smallest one that still
  fits the run view beside that drawer.
- **redraw** (terminal view, beside the x1/x1.5/x2 height presets) — for a terminal
  that has gone garbled. It always rebuilds *this* view: the log tail is re-read into
  a fresh emulator, which is what repairs output this browser missed across a
  reconnect. If **fit to my screen** is on it also asks the session itself to
  repaint, by holding it one row taller for a moment before the rebuild hands its
  real size back — that half is a write to a PTY every watcher shares, which is why
  the fit switch (already the one gate on writing sizes) decides whether it happens.
  Whether a given TUI repaints on being resized is the TUI's own behaviour; if it
  does not, tap again or use its own redraw key.
- **Ratchet settings** — how its session is *run* (model, harness, preset,
  agents fan-out, Slack/matrix threads), per platform instance: Platform settings
  → **Assistants** (cards **Launch defaults** and **Reminders**), or
  `GET`/`POST /api/assistant/config`. Each card says when its changes apply. Each
  value shows which layer decided it (an `LMER_PLATFORM_ASSISTANT_*` export beats
  what the card persists to `config.json`, and the card says so). Launch changes
  apply to the **next** incarnation — the running one keeps its context window
  until you restart it from the project chat. Standing orders are the chat's to
  edit and are deliberately not here. Thread permalinks go one per line; save and
  rotate to connect. The saved list survives rotations.
  Platform settings → **Chat and display** holds the chat pane's **Show
  Ratchet's working transcript** switch: off (the default) the pane draws the conversation only — your
  messages, and what Ratchet posted, asked and answered; on, its tool calls,
  watch events, hook re-prompts and unposted working notes appear muted beside
  them. Platform state (`chat_show_transcript` in `config.json`): the browser
  that saved it switches at once, and every other open drawer follows on its
  next status poll. `docs/COMMS.md` §4 has the table of what each view draws.
  Beside it, **Tint my messages with the project color** (on by default,
  `chat_tint_operator`) paints your bubbles in each chat with that project's
  hue, at a lightness where the message text and its header both clear WCAG AA
  in either color scheme; off, they use the theme's one operator color. The
  General project and a chat with no project always use that one color.
  The same switch paints a message from another project's Ratchet in that
  project's hue; off, or when the project is unknown, it uses one fixed peer
  color. **Scroll long messages inside their bubble** (off by default,
  `chat_scroll_long_messages`) caps a long message at a third of the screen
  with its own scroll bar; off, every message is shown at full length and the
  chat is the only thing that scrolls.
  **Enter sends messages** (on by default, `chat_enter_sends`) sets the
  keys in all three message boxes — the chat composer, a live session's ask
  reply and a stopped run's answer. On, Enter sends and Shift+Enter starts a
  new line; off, Enter starts a new line and Ctrl+Enter (Cmd+Enter on a Mac)
  sends. Ctrl/Cmd+Enter sends either way. On a phone or other touch-first
  device Enter always starts a new line, because it is the only newline key
  there; the send button under each box works everywhere. Send privately's
  editor is not one of the three: Enter there is always a new line.
  Workers accept the same links through `POST /api/sessions` (`targets`) or
  repeatable `lmer-ctl spawn --target-thread` flags. See
  [thread setup and overrides](COMMS.md#9-chat-thread-connectors-slack-and-matrix).
- **Open-question badge** — Ratchet's message box shows a bell, in its right-hand
  corner, with the number
  of its own questions to you that are neither answered nor withdrawn
  (`open_questions` on `GET /api/assistant`, counted from its ask channel exactly as
  the run view's ask dock counts them). It updates on the pane's status poll,
  whichever channel answered, and disappears at zero. Tapping it opens Ratchet's
  own run view and focuses the open questions there, answerable with an option or
  free text. The corner's space is kept while the bell is absent, so the box does
  not shift when it appears or clears, and tapping the bell does not focus the box.
- **Status strip** — Ratchet's pane draws its strip with orange meters and a
  **hide** / **show status** control remembered in this browser; run views and the
  run list are unaffected. `LMER_PLATFORM_STATUS_STRIP=0` on the daemon turns the
  strip off fleet-wide, and with it the context-rotation reminder, which reads the
  same figure ([LMER-CLI.md](LMER-CLI.md#lmer-specific-environment-variables)).
- **Thread icons** — every run row, the run view header and the Ratchet chat
  pane's toolbar carry two small icons, Slack and matrix. A dim one opens a
  one-field prompt for a thread permalink; a coloured one names the threads on
  hover, carries a count when there is more than one, and offers a link and a
  disconnect for each. Connecting and disconnecting happen **while the session
  runs** — nothing restarts — and doing it on Ratchet also moves its standing
  `threads` setting, so the connection survives a rotation. A run with no live
  session shows what it was connected to and offers no new connection. The same
  three calls are `lmer-ctl threads list|connect|disconnect`.
- **A message that never settles** — a message you sent is shown as a bubble until
  the harness writes that turn into its transcript, which is how a queued message
  stays visible. When one gets stuck there — a transcript gap, which is a bug rather
  than a wait — the × on the bubble takes it off the screen. Display only, for as
  long as the page is loaded: the message was sent, nothing is deleted, and if the
  turn does land later it appears as the ordinary transcript turn it always was.
- **Adopt / forget** — runs started outside the platform can be adopted into
  the fleet view (`+ run` → adopt, or `POST /api/runs/adopt`); ended runs can
  be forgotten from their card (undo window; nothing on disk is touched).
  Forgetting also dismisses a crashed card that a dead session keeps rebuilding,
  even for a run this orchestrator never tracked. A card whose host and project
  show as `—` names no run, so it is dismissed by its session instead
  (`POST /api/sessions/{id}/forget`, `lmer platform forget --session ID`). The
  reply says what happened: `forgotten` is whether the run was tracked, and
  `dismissed` is how many dead sessions' cards it now hides. The registry entry
  stays on disk as crash evidence, its log and transcript stay readable, and a
  live session stays visible until it ends. `POST /api/prune` is still the
  global sweep.
- **Service slots** — named single-occupancy bindings from a runner to a dev
  service on this host, declared under `slots` in `config.json` and shown as a
  row each under the runs list. Declare, edit and remove them from that section;
  the spawn dialog's picker offers the free ones, and
  `lmer-ctl spawn … --slot <name>` takes one from a shell. Changes apply on the
  next poll — nothing is restarted. Occupancy is derived from live sessions, so
  a slot frees when its session's process ends and a crash cannot strand one.
  Full reference:
  [SERVICE-MODE.md](SERVICE-MODE.md#service-slots-several-agents-one-dev-stack).
- **"stopped responding"** — a run whose session is up but whose agent stopped
  producing anything, with no stop recorded by the run itself. That is what a
  provider refusal looks like from outside: a spend limit, a `529 Overloaded`
  the retries gave up on, or any error that ended a turn the agent never came
  back from. The row moves onto the attention list and the assistant gets a
  digest, so nobody has to open a terminal to find out. Nothing is sent to the
  session — flagging is the whole behaviour.

  The note says how it was decided, and the three answers do not carry the same
  confidence: *the harness recorded a provider refusal* (the harness marks such a
  turn as one, and names the class — `billing_error`, `server_error` — so this is
  its own report rather than a reading of what the turn said), *it was given
  input and never answered*, or *flagged on silence alone* (the backstop below;
  no diagnosis is being claimed).

  | variable | default | what it sets |
  |---|---|---|
  | `LMER_PLATFORM_STALL_IDLE_SECONDS` | `600` | how long a session may be silent before the first two checks apply |
  | `LMER_PLATFORM_STALL_BACKSTOP_SECONDS` | `3600` | silence after which a run is flagged whatever its transcript says |

  Both also live in `config.json`, and **`0` turns either off** — the precise
  checks without the backstop is a coherent choice, and so is the whole feature
  disabled. A backstop below the first threshold is refused rather than
  quietly reordered.

  Two things it deliberately will not do. It does not fire while a session is
  *retrying* — a harness retrying an overloaded API is painting a countdown, so
  it is not silent, and it writes nothing to its transcript until the retries are
  exhausted (both measured against a real harness). It is caught at that point.
  And past the backstop threshold it stops trying to tell a halt from a genuinely
  long-running background command: an hour-old silence is flagged either way,
  which is the trade that keeps a halt this build cannot recognise — a harness
  with no readable transcript, or one that stops marking refusals — from going
  unnoticed forever.

  **On upgrade:** rebuild or re-pull the UI bundle (`lmer platform setup-ui`, or
  pull the platform image) alongside the daemon restart, or the fleet view
  renders the new chip as the raw word `stalled`. A restart is what makes the two
  config fields take effect; there is no migration, and an existing
  `config.json` without them takes the defaults.

- **Stuck teardown** — after the supervisor acknowledges an end request, a
  launcher that stays alive while its control plane continuously fails to
  respond is shown as **stuck teardown**. The assistant gets one digest naming
  the session, including its id in the digest's structured data. The daemon
  does not terminate it automatically; the operator or orchestrator decides
  whether to use exit. Wind down alone does not start this timer.

  Before typing quit, the supervisor allows up to six seconds for the daemon
  to confirm the acknowledgment over the authenticated bus. The API stays up
  through this bounded handoff even if the harness exits naturally first. This
  covers the daemon's five-second subscription reconciliation cycle. Without
  authenticated delivery to the daemon, shutdown proceeds and the detector
  remains unarmed.
  Container-written files cannot arm it. The subscriber identifies the platform
  session; the work-session id in the record stays intact.

  `LMER_PLATFORM_STUCK_TEARDOWN_SECONDS` overrides `stuck_teardown_seconds` in
  `~/.lmer/platform/config.json`; the default is **60** seconds. Accepts positive
  integers; zero, negative values and malformed values are refused. A blank
  environment value falls through to the config file. Restart the daemon after
  changing it, as with the halt-detection thresholds above.

  Timing starts at the first failed control-plane sample after acknowledgment.
  The detector samples every 30 seconds, so the warning appears on the first
  tick at or beyond the configured grace. An HTTP response, including an HTTP
  error, clears the loss interval. Missing local probe credentials cannot prove
  connection failure and also clear the interval.

  This is the safety net for shutdown. The supervisor first asks the harness to
  quit, allows 10 seconds, sends SIGTERM, allows another 10 seconds, then sends
  SIGKILL. A blocked PTY writer cannot delay this ladder. It reaps the harness
  before stopping the control plane, including when the PTY closes early or a
  descendant retains it. Transient tiny host dimensions preserve the previous
  terminal size; a headless session starts at 80 columns by 24 rows.

  Upgrade the session image, daemon, and UI bundle together. Existing sessions
  from older images do not publish the acknowledgment needed by this detector.

- **Digest nudges** — the daemon spools digests for Ratchet, and nothing reads
  that spool until Ratchet takes it. When digests sit there while the session
  is quiet, the daemon types one reminder into it. Defaults: one digest, three
  minutes. Full behaviour in the section below.

- **Context-fullness reminders** — when Ratchet's own status line reports that
  its context window has reached a threshold the operator set, the daemon
  recommends a rotation at its next breakpoint. Off by default; it never rotates
  anything itself. Full behaviour in the section below.

### Schema-form views

Three views appear only when the work repo is in schema form (#374). The fleet
payload's `state.mirror.form` says which form the mirror is in: `schema`,
`legacy`, or `null` when there is no mirror. It is a presence test for the
manifest and runs no validation. A legacy tree shows no change: nothing extra
mounts and no extra request is sent.

- **Sessions per target** — in a run's detail view, for a row that carries a
  `uid`, the "launches of this target" panel lists every session record in the
  run's `_runs/<slug>/` group, oldest start first. Each row shows the short uid
  (with a copy button), the `--<name>` suffix, chips for "this run", `live`, and
  the row's project when it differs from the run's, then the status, the record
  state (`active`, `stale`, `seeded`, …) and when it started. **resume** opens a
  form under that row (slot, direction, and project confirmation when needed) and
  posts the row's own `uid`, so it continues that launch and no other. A row this
  orchestrator does not track is read-only and says so; adopt it to continue it
  from here. The data comes from
  `GET /api/runs/sessions?host=&project=&slug=|uid=`, which reads the daemon's
  mirror without pulling, so a launch that pushed seconds ago can be missing for
  one interval.
- **Work repo** — once, at the bottom of the all-projects fleet view, because the
  work repo belongs to no single project. It holds the two panels below, both
  read from `GET /api/workrepo/schema`, and a **re-validate** button. It reloads
  when the mirror's HEAD changes.
  - **Unnamed repos awaiting adoption** — built from the validator's
    `tree.host-bucket` findings. Each bucket shows its path and a copyable
    `work adopt <host>/<project> <short-name>` line. Replace `<short-name>` with
    the name you want before you run it: the platform never derives a name, and
    the panel has no adopt action.
  - **Validator findings** — renders `lmer-schema validate --json` over the
    mirror, exactly as the CLI prints it for that tree. A form/tier header comes
    first, then a count summary, then each finding's severity, code, path and
    message. Only errors affect conformance. An unusable manifest is shown as
    the validator's verdict, not as an API failure.

The validation is cached per mirror HEAD for up to ten minutes, because
staleness findings move with the clock. **re-validate** (`?refresh=1`) runs it
again now. Neither route ever pulls, and a legacy tree is never validated.

## Assistant mentions and DM replies

The daemon owns Slack and Matrix ingress for the assistant. Enable
`LMER_ASSISTANT_MENTION_ROUTING=true` in its environment or `~/.lmer/.env`, set
the transport credentials and sender allow-lists below, and restart the daemon
once. Stop any standalone `lmer-slack-listener` or `lmer-matrix-listener`: they
are legacy entry points and are not needed here. Running a second Socket Mode
consumer can split Slack delivery between processes.

Ingress adds requests to the assistant's private inbox. It never starts an
`lmer chat` session. The assistant answers or starts a worker under the
operator's run-start policy. A mention does not automatically start an offline
assistant. See [admission and reply rules](./ASSISTANT-MENTIONS.md), including
connected-run ownership and the exact assistant-parent requirement for DMs.

### Slack app requirements

Slack uses [Socket Mode](https://docs.slack.dev/apis/events-api/using-socket-mode/),
the same transport as the legacy listener. This avoids enumerating and polling
every channel for mentions and needs no public HTTP endpoint.

- Set `SLACK_BOT_TOKEN` to the installed bot token and `SLACK_APP_TOKEN` to the
  app-level token with `connections:write`, for the same app/workspace.
- Enable Socket Mode and subscribe to bot events `app_mention` and `message.im`.
- Optionally also subscribe to `message.channels` (public channels) and
  `message.groups` (private channels). They need only the history scopes below.
  The daemon then hears replies in connected threads as they are sent, so a
  reply reaches its session within seconds and connectors stop polling Slack
  every few seconds. Nothing else is configured: each channel switches over once
  a pushed reply arrives in it, and falls back to polling if replies stop being
  pushed. See [COMMS.md](./COMMS.md), "The `conversations.replies` budget".
- Grant `app_mentions:read` and `im:history`, plus the existing history scopes
  for context reads (`channels:history` for public channels and `groups:history`
  for private channels). Keep `chat:write` for replies and `im:write` to start
  assistant DMs. Add `files:write` so runs' `--attach` files upload into their
  threads. Optionally add both `channels:read` and `groups:read` to map a
  project's mention channel by `#name`: the lookup lists public and private
  channels in one call and needs both, whichever kind the channel is. A channel
  ID or link needs neither. Reinstall the app after changing its granted scopes.
- Invite the bot to the channels where it should receive mentions. Membership
  still controls access to history; `not_in_channel` in the daemon log identifies
  a refused context read.
- Set `LMER_SLACK_DM_ALLOWED_USERS` to permitted Slack IDs or confirmed handles.
  Unset or empty admits nobody, including channel mentions. Handle entries need
  `users:read`; exact IDs avoid that lookup.
- With projects on, prefer **Platform settings → People and access**: add people
  by handle or id and grant each one channels and scopes. From the first grant,
  grants decide channel mentions and the allow lists decide DMs only. See
  [People and grants](PEOPLE-AND-GRANTS.md). Adding people by handle needs
  `users:read`.

### Matrix account requirements

Set `LMER_MATRIX_HOMESERVER`, `LMER_MATRIX_USER_ID` and
`LMER_MATRIX_ACCESS_TOKEN` for the existing bot account. Set
`LMER_MATRIX_ALLOWED_USERS` to permitted exact MXIDs; unset or empty admits
nobody. `LMER_MATRIX_ROOMS` optionally selects rooms to join and sync; otherwise
the daemon syncs all rooms the bot has joined. Room aliases are resolved by the
join response before they enter the sync filter. The first sync establishes a
cursor and ignores historical events; reconnects retain that cursor until the
daemon restarts. Encrypted rooms retain the existing transport limitations.

A failed selected-room join logs the room and error code and retries after
30 seconds. Successfully selected rooms continue to sync. If none of the
selected rooms can be joined, ingress reports `retrying` and waits for a join
to succeed; it never falls back to syncing all joined rooms.
The first sync after a selected room joins excludes that room's initial history.
Other selected rooms keep receiving fresh events, and reconnects retain this
per-room initialization state along with the cursor.

### Ingress health and failures

`GET /api/health` includes `ingress.slack` and `ingress.matrix`. Each contains
`up`, `state`, `last_event_at`, and `last_error`. These are local snapshots;
reading health never calls Slack or Matrix. The fleet UI's **Assistant message
ingress** panel shows the same state, last event time and last error.

`up` means the Socket Mode connection is live or Matrix sync succeeded.
`last_event_at` records receipt of an event, including refused events, rather
than the last empty poll. `last_error` retains the most recent error after
recovery, and is empty until a failure occurs. Times/errors reset at daemon
startup; inbox replay receipts remain durable.

Disabled routing reports `disabled`. No credentials reports `unconfigured`;
partial credentials reports `misconfigured` and names the missing variables.
One transport failing does not stop the other or the API. Initial failures retry
with bounded backoff; Socket Mode also reconnects through its SDK. Check the
app's subscriptions and channel membership when ingress is up but no event
arrives: connection health cannot verify an event the app never sends.

Every received event that is not admitted produces an `assistant_ingress_dropped`
daemon log record with its transport, identifiers and reason, such as `denied`,
`connected`, `unmatched_dm_parent`, `duplicate`, or `not_in_channel`. Message
bodies are not logged. Disabled submissions through the external API log
`disabled`. Transport failures also update health; limited Matrix sync timelines
log `limited_sync` because events may have been omitted by the homeserver.
There is no durable ingress outbox: after a failed admission, mention again
once the cause is fixed. External host listeners may still submit authenticated
`POST /api/assistant/requests` events through the same admission rules.

## Digest nudges

The digest spool is pull-only: the daemon detects questions, crashes, finished
work and signalled milestones, writes a digest, and waits. What reads it is a
watch Ratchet arms on itself — and a watch stops. A skipped re-arm, a stale
edge detector, a harness with no background-monitor tool at all: each ends with
digests sitting unread. Measured on 2026-08-19: ten digests over seventeen
minutes, live questions among them, and the operator noticed before the
assistant did.

So the daemon nudges. On each detection tick (30s) it types **one sentence**
into Ratchet's own session, over the same input path a wind-down uses:

```
[lmer platform] 4 digests have been waiting in your spool for 6 minutes and this
session has been quiet. This is an automatic reminder from the daemon, not the
operator, and it is not a new task: take the spool with POST
/api/assistant/pending, ...
```

**No digest is ever pushed.** The reminder says something is waiting;
`POST /api/assistant/pending` remains the only way out of the spool, which stays
the one bounded, scrubbed source.

### When a nudge fires

All five, or nothing is typed:

| condition | why it is there |
|---|---|
| the interval is non-zero | `0` is the off-switch, and the only one |
| an assistant is running | there is otherwise no session to type into |
| at least *N* digests are waiting | a threshold, not a trigger: one nudge covers however many arrived |
| the accumulation has waited past *X* | dated from the moment the spool went from empty to holding something |
| the session has been quiet for *X*, and has drawn at least one byte | a working assistant does not need telling, and a session whose harness has not rendered yet has no input to read |

The accumulation's age is deliberately **not** the age of the oldest digest still
in the spool. The spool holds at most 50, so on a loud fleet the retained ages
drift younger as older digests are evicted — reading them would mean the busiest
fleet is the one never nudged. A state written before this stamp existed falls
back to the oldest retained digest, and an inherited spool keeps its age across
the upgrade rather than being re-dated by the next digest to arrive.

"Quiet" is the in-container supervisor's own `idle_seconds`, which measures time
since the session last produced **output**. A long silent tool call therefore
reads as quiet, and a reminder can land mid-turn; the agent picks it up at its
next boundary. Where the daemon cannot obtain the reading at all — an older
image, a control plane that did not answer — it nudges anyway, because treating
"unknown" as "busy" would switch the safety net off on exactly the hosts least
able to notice. It does not then claim the session was quiet.

### One reminder per interval, and how it self-heals

The nudge stamps the spool, and the stamp restarts the interval clock — so a
spool still unread *X* later is nudged again, while the wait the sentence reports
stays the accumulation's own. Taking the spool clears the stamp and ends the
accumulation; whatever arrives next is a new one, owed its own reminder. It is
never one reminder per digest.

If clock correction leaves that stamp in the future, the daemon durably clamps
it to the current time once. The ordinary interval can then elapse across ticks
and daemon restarts; if the correction cannot be written, that future value is
ignored for the decision so it cannot silence the accumulation indefinitely.

The repeat is the remedy for the one thing the platform cannot know: the input
path proves the bytes reached the control plane and cannot prove the harness
registered the Enter that submits them. A reminder that vanished leaves an idle
session and a full spool, and the next window covers it. A reminder that landed
makes the session busy, which stops the next one with no bookkeeping at all —
the same property that means there is no separate "is it draining right now"
check.

Two error paths matter, and they are opposite:

- A send that was **refused**, or a control plane that could not be reached,
  typed nothing. Nothing is marked and the next tick retries.
- A send that raised **after** delivering — a control plane acknowledging
  different bytes than were sent — put the bytes in the session. It is bounded
  like a clean send, because repeating it every tick is the failure the bound
  exists to prevent. A transport failure cannot be told from either and is
  treated as retryable: a duplicate reminder beats a lost window.

The bound does not depend on the state file being writable. The daemon remembers
the nudge in memory for the accumulation it was about, which matters because the
outage that stops it recording a nudge also stops Ratchet draining the spool —
without that memory, an unwritable `assistant.json` turned the interval into the
30-second tick.

### When the assistant is not taking its spool

A reminder can't help an assistant that can't act, for example one whose
harness login expired overnight. Repeating it every interval used to mean
hundreds of inputs a day into a session that could do nothing with them, while
the operator heard nothing. So the nudge backs off (#584):

- **After 3 unanswered nudges, typing stops.** A nudge counts as unanswered
  once its own interval has passed without a take. The back-off decision still
  needs every condition above, so a busy assistant is neither nudged nor
  reported.
- **Then the operator gets one message.** The daemon posts it itself into the
  assistant's standing threads: the project's `threads` setting, or
  `assistant_threads` outside projects mode. It gives the waiting count and the
  wait, and says that reminders have stopped. The post carries no
  session attribution, so a connector watching the thread treats it as its own
  echo and doesn't type it into the assistant.
- **It names a known marker, never a diagnosis and never terminal text.** The
  daemon searches the tail of the assistant's terminal for a fixed list of
  markers (`Login expired`, `Please run /login`, `authentication_failed`,
  `rate_limit`) and names only the one it saw last, for example "its terminal
  shows `Login expired`". Nothing else the terminal drew leaves the host. When no
  marker is there, the message says the platform saw no known reason.
- **Once per episode.** An episode ends when a new assistant incarnation starts,
  when the spool is taken, or when moving a run empties the spool. Any of these
  restores the 3 nudges and allows one more message. The count and the signal
  stamp are stored beside `nudged_at`: in `assistant.json`, or in the project
  database in projects mode. The daemon also records them in memory before each
  write, so a store that refuses writes can't turn the message into a post every
  tick. A count or stamp written after a take has landed is refused, so it can't
  carry over into the next backlog.
- **Codex counts 3 too.** The one native wake a codex assistant gets per
  accumulation comes before the reminders and doesn't count, so it sees 4 inputs
  before typing stops.

If no standing thread exists, the `assistant_stalled` event in `events.jsonl` and
the `platform_assistant_stalled` warning are the whole signal. If every thread
refuses the post, the episode stays unsignalled and the daemon tries again one
interval later. Every attempt is recorded in an `assistant_stalled` event with
the threads it reached, the failures (scrubbed) and the marker.

### Projects mode: merged digests

A project's spool is never truncated, unlike the 50-note spool outside projects
mode. Instead, the two digest classes that repeat on a quiet fleet are merged
as they arrive:

- A new `stale_runs` check-in absorbs the project's earlier ones. The merged note
  names every run any of them named, uses the newest details for each, and counts
  the check-ins it absorbed in `data.check_ins`.
- A routine `session_comms` batch absorbs that session's earlier routine note.
  A batch is routine only when every record in it is a `note`. Connector-health
  notices, such as delivery retrying or recovered, are filtered out before the
  spool and never reach a batch. The counts add up and the note keeps the latest
  lines. The full record is still in the session's comms feed.

Questions, conversation requests and attention digests are never merged or
dropped. A comms batch holding anything other than notes stays a note of its
own: a question, a milestone, a close, a relayed command or answer, a record
with no kind, or a kind added later. Notes
spooled before this change carry no `routine` tag and are left as they are until
they are taken.

### Muting a run

A run you are steering directly, such as a `chat` run attached to a Slack
thread, still sends every message, reply and note to the assistant as
`session_comms`. Mute it to stop that:

```
lmer-ctl runs mute <host>/<project>/<slug|uid>
lmer-ctl runs mute --session <session-id>     # by session
lmer-ctl runs unmute <host>/<project>/<slug|uid>
```

The routes are `POST /api/runs/mute` and `POST /api/runs/unmute` with
`{host, project, slug|uid}` for a tracked run, and
`POST /api/sessions/<id>/mute` and `/unmute` by session. A session's routes are
scoped to that session's project like every other session route. The run view's
exit tab has the same toggle beside forget, and the fleet row shows a `muted`
chip and carries `muted: true` (so `lmer-ctl status` shows it too). Each change
is a `run_muted` or `run_unmuted` platform event that names who made it.

If the platform's state is briefly busy (the project database is locked by
another writer, or the mute state could not be written), a mute route answers
`503` with `Retry-After` and a `detail` of `{code: "state_busy", message,
retryable: true}`. Both verbs are idempotent, so retry.

Any other route that finds the project database locked also answers `503`
`state_busy` with `Retry-After`, and `retryable` says whether a retry is known
to be safe. It is `true` only when the lock was hit while the request was being
bound to its project, before anything ran. Otherwise it is `false`: the
request may have partly applied, so retry it only if it is idempotent (a spawn
or a project create is not), and check its effect first.

Every change (a non-GET route) runs inside the daemon's project operation,
one at a time, and some changes hold it for a while: an assistant starting or
stopping, or a launch. A change that waits more than 30 s for its turn is
answered `503` with `Retry-After: 2` and a `detail` of
`{code: "project_operation_busy", message, retryable: true}`. It is refused
before anything ran, so any request can be retried as it is. Before #744 such a
request waited as long as the change in front of it took. Who resends it:

- `lmer-ctl` sends the change up to 4 times in all, pausing 2 s between, and
  then prints the last refusal with `attempts` and `elapsed_seconds`. Every
  busy answer comes after the daemon's own 30 s wait, so a change can take about
  two minutes before `lmer-ctl` gives up.
- The host listeners' mention forwarding (`POST /api/assistant/requests`)
  sends a mention twice at most, pausing 2 s between, so it gives up after about
  62 s while the daemon stays busy, close to the 60 s one request could wait
  before. When the second call gets the lock late and then meets a slow
  homeserver, the listener can go about 92 s without a sync (30 + 2 + 60). The
  Matrix listener does not sync while it forwards (#752), so a longer resend
  would stall it.
- The web UI shows the message; try again.

A `project_operation_busy` answer without `retryable: true` (and without
`Retry-After`) was refused after its request had started, so it is not resent.
The web terminal's socket is not bounded: typing, resizing and the log stream
wait out a long hold as before.

While a run is muted:

- Routine records are not spooled to the assistant: messages, replies and notes
  the agent wrote, and messages, answers, relayed commands and closes a person
  sent from a terminal, a chat thread, the platform's UI or API, or the
  assistant itself. They are still journaled, so the chat pane and connected
  threads show them as before.
- Everything else still spools: questions, milestones, any record kind added
  later, and anything the platform says on its own account, such as a Codex
  delivery that needs review or a thread that disconnected. The detector's
  digests for the run (`live_question`, `question`, `crashed`,
  `critical_error`, `yield`, `complete` and answered questions) are unchanged.
- The run is left out of `stale_runs` check-ins and its row shows no stale
  marker. A `stalled` condition is not spooled, though the fleet view still
  shows it, labelled, in the fleet list. That covers every way a stall is recognised: silence,
  input nothing answered, and the provider refusing every turn.

Unmuting restores delivery from that point. Nothing suppressed while muted is
replayed, including a `stalled` condition that is still standing. A run still
idle after unmuting is named by the next `stale_runs` check-in as usual.

Mute is platform state on this orchestrator, like run titles: it is not visible to
another orchestrator or to the agent in the container. Muting a session whose run
is tracked mutes the run, and the run stays muted across resumes and answers;
on a schema-2 mirror the new execution's row inherits the mute before its session
starts. A legacy run renamed to `<slug>--<name>` stays muted for the sessions
that register under its slug, unless the bare `<slug>` is tracked as a run of
its own, which keeps its own mute. Resuming or answering the renamed run tracks
its slug too, so the mute is carried there before the session starts.
Unmuting either one, the renamed row by key or the live row by its session,
clears both, so the next resume starts unmuted. A resume that names a
different taskdef starts a different run, which starts unmuted. A session with no tracked run is muted on
its own registry entry and the flag ends with that session; its answers and
withdrawn questions still reach the assistant, because nothing else would tell
it the question was settled. Unmuting a run also clears a mute set on one of its
sessions before the run was tracked. Forgetting a run drops its mute.

### Confirming a crash

A `crashed` digest claims two things: that a session died, and that its run
committed nothing. The second half is read off the work-repo mirror, and a
detection tick deliberately does *not* pull it — so a run that pushed its final
state and exited inside the throttle window looks exactly like one that never
pushed at all, and was announced as a death with its work declared lost (#324).

The claim is therefore re-read against a mirror forced to catch up, and only
when such a signal is fresh in that tick's diff — never on a tick that found a
crash standing, and never on one that found none. `work_repo_pull_interval`
keeps its meaning for all the traffic the confirmation is not for.

What the forced read costs, because it is what the next reader will budget
against: a second whole `build_state`. That is the fetch in `list_tracked()`, a
`resolve_run_dir` per tracked run, the titles, the ask channel and the check-in
fold — plus, since no `activity` mapping is handed in, one control-plane HTTP
read per *live* session at `ACTIVITY_TIMEOUT_SECONDS` each. On a busy fleet with
a few unreachable containers that roughly doubles the tick and can push it past
the detection interval. It is the right trade on an event this rare, and worth
knowing before a second such read is added.

A confirmation that fails delivers the crash anyway: the absence may be real,
and a mirror that will not answer is the worst moment to go quiet about a
session that died.

### Configuration

| variable | default | what it sets |
|---|---|---|
| `LMER_PLATFORM_NUDGE_AFTER_SECONDS` | `180` | how long the spool waits, and how long the session must have been quiet |
| `LMER_PLATFORM_NUDGE_PENDING_THRESHOLD` | `1` | how many digests it takes |

Both also live in `config.json` and on `GET`/`POST /api/assistant/config` under
`nudge`, and both are re-read on every tick — a change applies without a daemon
restart or an assistant rotation. Precedence is the platform's usual chain: the
export beats the file beats the default, and each value reports which layer
decided it.

`LMER_PLATFORM_NUDGE_AFTER_SECONDS=0` disables the nudge entirely and is the only
off-switch. The threshold has a floor of `1` — a nudge about an empty spool is
not a feature — and a ceiling of `50`, the spool's own capacity, since a higher
threshold could never be met and would be a second off-switch nobody documented.
An unusable value costs its own layer with a warning and falls through to the
next, rather than stopping the daemon over a reminder interval; an explicit write
through the API is refused with a 400 naming the field.

**On upgrade:** restart the platform daemon to run the new tick stage. There is
no migration — the three state fields are additive and tolerate absence — and no
image rebuild or container passthrough, since the daemon reads both settings
itself. A host that does not want the feature sets the interval to `0`.

## Context-fullness reminders

Ratchet fills its context window over a working day, and it cannot see its own
fullness as a threshold — the figure exists, but reading it means asking the
platform about itself on a schedule, which is the polling the whole design keeps
out of the assistant's turns. So the daemon holds the number.

Set `rotation.context_threshold` (a percentage, `0` is off and is the default)
and on each detection tick the daemon compares it against what Ratchet's own
harness publishes on its status line. When the reading reaches the threshold it
types **one sentence** into that session, over the same input path the digest
nudge uses — including that path's harness-specific delivery: on a codex
assistant a reminder the native adapter refuses is not marked as sent, and the
next tick asks again under the same delivery id, which the adapter replays only
if it never submitted the first one:

```
[lmer platform] Your context window is at 71 percent and this host's rotation
threshold is 70 percent. This is an automatic reminder from the daemon, not the
operator, and it is not a new task: nothing has been rotated and nothing will be
without you. Finish what is in front of you, then rotate yourself at the next
clean breakpoint ...
```

**Nothing here rotates anything.** The daemon recommends; Ratchet decides, and
what a good breakpoint is lives in the `orchestrate` taskdef — no open question of
its own, no digest taken and not yet acted on, no half-finished brief, and never
mid-decision. A daemon that rotated on a number would end a context window in the
middle of the operator's sentence.

### When a reminder fires

All six, or nothing is typed:

| condition | why it is there |
|---|---|
| the threshold is non-zero | `0` is the off-switch, and the only one |
| an assistant is running | there is otherwise no session to type into |
| its harness published a `context.percent` | the reading is the harness's, and not every harness has one |
| the reading is not older than 10 minutes | a reading is a fact about a moment, and a publisher that has stopped must not keep recommending on an hour-old figure |
| the reading is **at or above** the threshold | 70 is the number the operator asked to hear about, so reaching it is reaching it |
| no reminder went to this session in the last 15 minutes | the repeat window |

The reading is `context.percent` from [SESSION-STATUS.md](./SESSION-STATUS.md):
the percentage of the window **used**, `0`–`100`. Its age is the reading's own
where the harness dates it and the document's otherwise — a status line that
re-publishes a figure it can no longer refresh would otherwise look permanently
fresh.

**The age bound is also why a reminder lands while Ratchet is working.** A
status line is published when the harness renders one, which does not happen
while a session sits idle at its prompt — so an assistant that has been idle for
longer than the bound has no usable reading and is told nothing until it is
active again, and then within a tick. That is the opposite of the digest nudge,
which exists to reach an idle session, and it is the right way round for this
one: what the reminder asks for is a decision at a breakpoint, and a session with
no turn in progress has no breakpoint to take it at. Where a harness publishes none
the daemon says so **once per incarnation** — one
`platform_assistant_rotation_unreadable` log line and one
`assistant_rotation_unreadable` record in `events.jsonl` — and then stays quiet,
rather than alerting on a figure it does not have. Codex and pi status-line parity
is tracked separately.

### Delivery, and why a reminder can be attempted more than once

The line travels the same input path as the digest nudge, which means it inherits
that path's harness-specific delivery. On a **codex** assistant the native
adapter is the transport, and three of its properties decide what the daemon may
record:

- A refusal is not an exception. The adapter answers 200 carrying
  `state: rejected` or `uncertain` and there is no fallback to terminal
  submission, so a reminder is only ever marked once the adapter reports the
  model actually took it.
- `uncertain` means the submission may have landed. It is never replayed and
  never recorded as a recommendation — an unknown outcome is not evidence that
  anyone was told.
- Receipts are keyed on a delivery id, and **reusing an id with different text is
  refused outright**. So one reminder attempt is one id and one frozen sentence:
  a retry after a refusal re-offers byte-identical prose under the same id, and a
  new crossing or a new repeat window gets an id of its own.

A consequence worth knowing when reading a reminder that arrives late: it reports
the percentage that *triggered* it, which may be a point or two below the reading
by the time it lands.

### One reminder per crossing, and the window

The reminder repeats at most every 15 minutes while the reading stays at or above
the threshold, for the digest nudge's reason: the input path proves the bytes
reached the control plane and cannot prove the harness registered the Enter that
submits them, so the remedy for a lost reminder is the repeat rather than a claim
that it landed.

The 15 minutes is **not** configurable. The group has one knob deliberately: what
an operator tunes is the percentage they want to hear about, and the interval is a
property of what the reminder is — a recommendation about a decision taken at a
breakpoint, not a wake-up about work waiting.

If the reading falls back below the threshold — a compaction, a fresh
incarnation — the window ends with it, so the *next* crossing is announced
immediately instead of a quarter of an hour later. The bookkeeping is the daemon's
own memory, keyed on the session it typed into, so a rotation never inherits a
window and a successor is never held quiet by a reminder its predecessor received.
A daemon restart while a reading sits above the threshold costs one extra
reminder, which is the whole price of not storing it.

### Reserved assistant capacity

`max_concurrent_sessions` limits **workers**. Ratchet has one additional,
reserved place: with a limit of eight, eight workers and one assistant may run
at the same time. A full worker pool does not prevent assistant startup or
replacement, and starting or rotating the assistant does not free a place for
a ninth worker. The worker occupancy remains 8/8 during that rotation.

This applies to `POST /api/assistant/start`, operator-initiated
`POST /api/assistant/rotate`, self-rotation through `lmer-ctl rotate`, and the
supervisor's startup and recovery paths. They share the same launcher, which
applies the worker limit only to worker launches. Worker launches through
spawn, answer, and resume remain subject to that limit, including workers
requested by the assistant. The reservation follows the server-selected session
kind; naming the `orchestrate` task does not grant it.

The existing assistant lifecycle lock and live registry check still prevent
duplicate assistants: a second start returns HTTP 409. Rotation stops the old
assistant before publishing its successor, without stopping any worker. The
successor inherits the handoff and pending updates; retained
[conversation history](./ASSISTANT-HISTORY.md) links the generations. Old
conversation text is not automatically inserted into the successor's context.

Capacity admission still runs inside the shared launch lock, alongside request
validation and publication safeguards. Reserved assistant capacity does not
guarantee that a process can start when host resources or other launch
requirements are unavailable. Configured **service slots** are a separate
ownership mechanism and are unaffected.

### Rotating Ratchet, and who may

Ratchet can rotate **itself**:

```sh
lmer-ctl rotate --handoff -     # or --handoff-file PATH
```

That writes the handover through `POST /api/assistant/handoff` and then calls
`POST /api/assistant/rotate`. The handover goes first on purpose: a rotation the
daemon declines still leaves the note stored, so the operator's own rotate — or
the supervisor's respawn after a crash — is as briefed as the planned rotation
would have been.

**The rotate call does not return.** The daemon ends that container to start the
successor, so from inside it a dropped connection is what success looks like; the
CLI reports it as a transport error and claims nothing, because a dropped
connection is equally consistent with a daemon that died. The receipt is the
successor: a fresh `generation` on `GET /api/assistant`, with `handoff` the note
its predecessor wrote and the digest spool preserved for it.

**Who may rotate is unchanged.** This adds a caller to an existing route, not a
route and not a caller class: Ratchet's minted credential (#244) already opens
what the operator's shared secret opens, and an unauthenticated rotate is still a
401. The operator-initiated rotate — the chat drawer's restart, or the route by
hand — is untouched.

### Asking every Ratchet to rotate

The app bar's rotate button (issue #646) asks **every** running project
assistant to rotate itself, with an optional reason. A phone's app bar has no
room for it, so there it is **Ask every Ratchet to rotate** under Platform
settings, which has the same button at every width. It lists the instances it
will reach (project and generation) before you confirm, then shows each one as
requested, then rotated once its project reports a later generation.

It asks; it does not rotate. `POST /api/assistant/rotate-all {reason?}` posts
one record on each running assistant's bus (`channel=platform`,
`author=operator`, `ref=rotate-request:<id>`) asking it to write a handover that
names the request and its reason, then run `lmer-ctl rotate` at its next
breakpoint. Nothing is stopped, so an assistant mid-task finishes its step
first. `GET` on the same path lists who a request would reach. Both are
operator-only: an assistant or connector credential gets a 403. A stopped or
waiting assistant is listed and not asked, and one whose session has no message
bus (an image older than the unified channel) is reported as not reached. The
reason is one line of at most 500 characters, and a reason holding a character
that does not print (a control, a format character such as a bidi override, a
lone surrogate) is refused, the same rule as a private send's purpose.

### Sending one message to every Ratchet

The app bar's message button, beside the rotate button (issue 782), sends one
message to every running project assistant. On a phone it is **Send a message
to every Ratchet** under Platform settings, in the Assistants section.

The dialog lists every project. Each project whose Ratchet is running has a
checkbox, ticked by default; a project whose Ratchet is not running (stopped,
starting, rotating, failed) is listed as not running and is skipped. Nothing is
queued for later and nothing is stored as a standing order. After sending, the
dialog shows each project as delivered, not selected, not running, not reached
(the session has no message bus), not sent (nothing can be on its bus: the bus
refused it, or the session could not be reached at all) or may not have arrived
(the request went out and the answer was not a clean refusal, so the record may
be stored: check that project's chat before sending again). Replies come back in
each project's own chat. The text clears once the receipts are back, and the
dialog keeps no text, selection or receipts after it closes. A message over the
limit is refused rather than cut; the limit is the bus's own rule, counted in
characters after the bus trims the text and writes control characters out.

Each Ratchet receives the text exactly as if you had typed it into that
project's chat: the same record, tag (`[platform · operator]`) and authority,
shown in that project's chat history and mirrored to its connected Slack and
Matrix threads like any typed message. It is not a peer message and carries no
broadcast marker.

`POST /api/assistant/broadcast {text, workspace_ids}` posts it; `GET` on the
same path lists who it would reach and the text limit (the bus's 16384
characters for a message). `workspace_ids` is required and names the ticked projects
(`""` is the single assistant when projects are off); an empty or missing list
is a 400, so a client that loses its list sends nothing rather than everything. The body sets the
text and the selection only: channel, author and credential come from the
caller. Both routes are for the operator in person — an assistant or connector
credential gets a 403, and so does an operator-credential call that names
another principal with `X-Lmer-Principal` (the Matrix bridge acting for a
sender). That header is identification, not a boundary: the shared secret is
the credential. One `assistant_broadcast_sent` event records each project's outcome
and the text's length, never the text.

### Temporary standing orders

Rules with an end, such as "until the weekly limit resets, dev runs use astra", sit beside the permanent standing orders as short, titled **temporary orders** (issue #448). Each Ratchet reads the orders in force right after its permanent document. They never count against that document's 4000 characters. While in force, a temporary order overrides any permanent order it contradicts; when it ends, the permanent order applies again.

After upgrading to a version with temporary orders, rotate running Ratchets (`POST /api/assistant/rotate-all`): a running Ratchet picks up the instructions for them only at its next start.

- **In the pane.** The standing-orders button in Ratchet's toolbar carries an orange badge with the number of orders in force; with none in force it looks as it always did. The button opens a menu with:
  - one line per order, with its end date, and **all projects** for a host-wide order;
  - an **Inactive** group;
  - **+ Add temporary order**;
  - **Permanent standing orders…**, which opens project settings.

  Each order's line opens **View**, **Edit** (**Reactivate** when inactive), **Sync to all Ratchets** and **Delete**.
- **In chat.** Tell Ratchet the rule. It confirms a title and the wording with you in one line, then stores it. Ratchet stores an order only on the operator's word, never on a request from someone else in a thread. A change Ratchet makes shows in its pane as an *lmer platform* line. A change you make reaches Ratchet as a `standing_orders_changed` digest.
- **All projects.** A host-wide order is one record. To make one, switch **All projects** on in the dialog, or use **Sync to all Ratchets** on a project order to move it there.
  - Editing or deleting it from any project changes it everywhere.
  - It records who set it and who last changed it, and for a Ratchet, from which project. View, `lmer-ctl orders list` and each Ratchet's `temporary_text` show it.
  - Every running Ratchet gets a digest.
  - A stopped Ratchet, or a project created later, reads the current list at its next start.
- **End dates.** End dates are optional. A bare date means the end of that day, UTC. Past it, the order is **inactive**:
  - it stays stored and listed, but is no longer served to any Ratchet;
  - each running Ratchet it applied to gets one digest saying so.

  To reactivate it, give it a new date, or none. Nothing is ever deleted automatically.
- **Limits.** Titles are 1–80 characters and text 1–1000, with at most 20 orders per project and 20 for all projects. A refusal names the field.
- **Conflicts.** Every edit and delete names the `version` it read. A stale version is refused with 409, so two writers never silently overwrite each other. The edit dialog then offers a reload; Sync and Delete ask you to open the menu again. An edit that changes no value is refused with 400.

Routes (each is scoped to a project, like the rest of `/api/assistant/*`):

| Route | Does |
|---|---|
| `GET /api/assistant/instructions` | also answers `temporary` (orders in force) and `temporary_text` (the block Ratchet reads: a heading, then per order a `### "title"  (platform note)` line and its text with every line quoted by `> `) |
| `GET /api/assistant/instructions/temporary` | every order visible here, each with `active` |
| `POST /api/assistant/instructions/temporary` | `{title, text, expires_at?, scope?}`, where `scope` is `project` or `all` |
| `PATCH /api/assistant/instructions/temporary/{id}` | `{version, title?, text?, expires_at?, scope?}` |
| `DELETE /api/assistant/instructions/temporary/{id}?version=N` | delete one |

Other surfaces:
- `GET /api/assistant` carries `temporary_orders: {active, inactive}` for the badge.
- `lmer-ctl orders list|add|edit|rm` mirror the routes; `orders get|set` remain the permanent document.
- The store is `temporary_orders.json` in the platform directory.
- Every stored change appends a `temporary_order_*` event carrying the title and the text's length, not the text. Telling the running Ratchets is best effort: if it fails, the reply and the event carry `announce_error`, and the pane says no Ratchet was told.
- An entry in `temporary_orders.json` that a hand edit left malformed is skipped and logged, and kept on disk. A whole file that no longer parses is different: the platform's store renames it to `temporary_orders.json.bad-*` and starts afresh, so no orders are served until you restore it from that copy.

### Standing orders after a compaction

A Ratchet reads its standing orders when it starts. When its harness compacts its context, the summary keeps only part of them. So after each compaction the platform hands the orders back as they are at that moment, permanent and temporary, with nothing for you to do (issue #818). A change to the permanent document reaches a running Ratchet as well.

After upgrading, rebuild or pull the new lmer image, then rotate running Ratchets (`POST /api/assistant/rotate-all`). The hook, its claude and codex wiring and the pi extension are baked into the image, so a rotation on the old image starts a Ratchet without them, and nothing says so.

- **What Ratchet gets.** One block, headed `## Standing orders, re-sent after a compaction (platform)`. It carries no time, so the same orders always give the same text. It contains the permanent document with every line quoted by `> `, followed by the temporary orders in their usual form. No line you wrote can pass for a heading, a platform line or a sender tag. Ratchet's instructions say the block replaces whatever its summary kept.
- **When.** Only after a compaction. A new start, `/clear` and a resume send nothing: the start already reads the orders.
- **Too long, or no answer.** When the block would be longer than 8,000 bytes (UTF-8; codex keeps hook text up to about 10,000 bytes), or the platform cannot be reached, Ratchet gets one line instead:
  `[lmer platform] Your context was compacted. Re-read your standing orders now: lmer-ctl orders get`
- **Quiet.** The block lands in the model's context as system text. It is not a chat message and nothing is typed into the terminal.
- **Ratchets only.** Worker runs and fan-out children get nothing. On claude and codex, neither does a harness Ratchet runs itself, because the hook checks the process tree. On pi the check is the environment only: a pi that Ratchet starts by hand through `pi-runner.sh` inherits that environment and would get the block after its own compaction.

| Harness | After a compaction |
|---|---|
| claude | `hooks/standing_orders.py` on `SessionStart` with matcher `compact` (`agent-files/claude/settings.json`); its `additionalContext` becomes system context |
| codex | the same hook, `[[hooks.SessionStart]]` with matcher `compact` in `agent-files/codex/requirements.toml` (codex rust-v0.133.0 or later); its `additionalContext` becomes developer-role context. The hook writes JSON because codex reads stdout that starts with `[` as JSON |
| pi | `libexec/pi-standing-orders.js`, loaded by `pi-runner.sh`: on `session_compact` it reads the block and adds it as a system message to every later request until a new session; a later compaction replaces it. It reads the block again before each run, so a change reaches the next run; within one run, the copy read at its start is sent. The message changes only when the text does, so the provider keeps caching the conversation behind it. Cost per request after a compaction: the block as input (at most 8,000 bytes, about 2,000 tokens, cached while unchanged); per run, one local read of at most 5 s |
| agy | **not re-sent**: agy reports no compaction. Ratchet's instructions tell it to re-read the orders itself (`lmer-ctl orders get`) when it finds its context was summarized |

The hook prints only when the session is a Ratchet's and the process is that session's own harness:
- `LMER_SESSION_KIND=assistant`, no `LMER_FANOUT_CHILD`, and the platform URL and credential are set;
- on claude, the hook's parent is the supervisor's own child, or a shell it ran (the activity hook's check);
- on codex, past any shells, the first process is the supervisor's child, or the child of a `node` the supervisor started. The supervisor runs `codex app-server` through the npm wrapper, and the hooks run in that process. A harness Ratchet runs itself has Ratchet's harness as its parent, so it gets nothing.

Neither codex nor pi has yet been run against a live harness here: the codex chain and the pi extension rest on their source and on tests.

**A change to the permanent document.** When you save it, from the pane or with `lmer-ctl orders set` and the operator credential, the project's running Ratchet gets a `standing_orders_changed` digest, the kind temporary orders use: "The operator changed the permanent standing orders; re-read GET /api/assistant/instructions."
- Ratchet's own writes send no digest, and neither does saving the same text. A write by a connector credential is told as "A platform connector changed…".
- Every stored change appends a `permanent_orders_changed` event with the author and the text's length, not the text.
- Telling Ratchet is best effort: the document is stored either way. When listing the running Ratchets fails, the event carries `announce_error`. When spooling to one Ratchet fails, the platform log records it (`platform_standing_orders_digest_failed`), the event leaves that project out of `digests`, and `announce_error` stays empty, as for temporary orders.

| Route | Does |
|---|---|
| `GET /api/assistant/instructions/resend` | `{text, form: full\|pointer, bytes}`: the block, or the pointer line over 8,000 UTF-8 bytes; `bytes` is the full block's size in UTF-8 bytes, the unit of that limit |

### Ratchet's task list

Ratchet files things that need you but block nothing as **tasks**. Examples: an MR that is reviewed, green and ready to merge, a re-test, a credential to add, a switch you own. Each project's Ratchet keeps its own list.

**Where you see it:**
- **App bar:** when something is waiting, a count sits beside Ratchet's badge. On a phone it sits in the bar's second row, at the end, beside Ratchet's status; there the status text gives way first, so the project's name stays readable. In the all-projects view it counts every project. Clicking it opens the chat with the list expanded, even if you collapsed it earlier.
- **Chat pane:** the list is a strip at the top. Its header line is also a one-line state of the project: *2 for you · 2 live · 1 need you · 3 idle*. "Idle" counts runs that are not live, not waiting on you and not complete.
- **Collapsing:** clicking the header collapses the strip to that one line. The browser remembers this per project.
- **When nothing is waiting:** the strip and the count are gone.
- **When the list cannot be read:** the count shows **!** and the strip says the list could not be loaded, with the reason. It never looks like an empty list.

**Working through a task:**
- The chevron opens a task's description and a note field.
- **send** sends the note to Ratchet and keeps the task.
- **done** clears the task, and whatever is in the note field goes with it.
- A cleared task leaves an **undo** line for 8 seconds. After that the clear is sent, **undo** goes, and Ratchet receives it as an `operator_task_cleared` digest, which also shows in the chat history.
- **done** means both "I did it" and "this no longer matters". Ratchet checks the effect, for example that the MR is merged, before acting on what the task unlocks.
- If the digest cannot be stored, the clear fails and the task stays. If a clear is retried after Ratchet was already told, its digest says it may repeat the earlier one.
- If you close the page inside those 8 seconds, nothing is sent and the task stays.

**Limits:**
- Ratchet can withdraw a task it filed (`lmer-ctl task done`) once it no longer applies.
- Only a project's assistant credential can file, change or withdraw tasks, and only the operator can clear them or send notes. Connector credentials are refused.
- A project holds at most 50 open tasks.
- Tasks are never posted to Slack or Matrix.

Routes: see [PROJECTS.md](PROJECTS.md#explicit-api-and-cli-destinations).

### Configuration

| variable | default | what it sets |
|---|---|---|
| `LMER_PLATFORM_ROTATION_CONTEXT_THRESHOLD` | `0` (off) | the percentage of the context window at which a rotation is recommended |

It also lives in `config.json` as `rotation_context_threshold` and on
`GET`/`POST /api/assistant/config` under `rotation`, beside `checkin` and
`nudge` — all three are re-read on every tick, so a change applies without a
daemon restart and without a rotation. Precedence is the platform's usual chain:
the export beats the file beats the default, and the value reports which layer
decided it. The settings screen in the chat drawer edits all four numbers.

`0` disables the reminder and is the only off-switch. The ceiling is `100`,
because the figure it is compared against is itself a percentage clamped to 100 —
a higher threshold could never be met and would be a second off-switch nobody
documented. An unusable value costs its own layer with a warning and falls through
to the next, rather than stopping the daemon over a reminder; an explicit write
through the API is refused with a 400 naming the field.

**On upgrade**, in this order, because three of the four moving parts live in
different places:

1. **Build or pull the matching session image.** `lmer-ctl` and the `orchestrate`
   taskdef are baked into it (the repo is copied in at image build). The source
   and taskdef mounts that make edits live are *developer mode only*, so on an
   installed host an assistant from the old image has neither the `rotate` verb
   nor the breakpoint instructions — however new the daemon is.
2. **Restart the platform daemon** to run the new tick stage.
3. **Rebuild the UI bundle** for the settings screen.
4. **Replace the incumbent assistant.** A new image does not touch a running
   session, and `ensure_running` deliberately keeps a live one — so rotate or
   restart it through the usual operator path (the chat drawer's restart, or
   `POST /api/assistant/rotate`) before relying on the reminder. Until then the
   daemon can recommend a rotation to a session that cannot perform one.

Then set a threshold: the feature is off until an operator does. There is no
migration — nothing new is stored — and no container passthrough, since the
daemon reads the setting itself.

## Ratchet's memory

The assistant's harness keeps an agent-memory directory — small fact files and an
index it re-reads at the start of every incarnation. That directory lives inside
the container, so it used to reset on every rotation: a lesson learned in the
morning was gone by the afternoon. The platform now mounts one host directory into
every incarnation instead.

- **Where:** `~/.lmer/platform/assistant-memory/`, one per host, owner-only. It
  survives rotation, a daemon restart, and the container's `--rm`.
- **Platform-local, deliberately.** This is the same kind of state as the handoff
  note and the standing orders — it is *this* host's, and it syncs nowhere. Worker
  sessions have their own per-project memory route through the work repo
  (`LMER_PERSIST_AGENT_MEMORY`); for assistant sessions that route is switched off
  inside the container, so operational notes about your fleet cannot end up in a
  shared repository.
- **Curated by the assistant, not by the platform.** Nothing here is ever trimmed
  or deleted. Above 256 KiB or 50 files a spawn logs a warning and records an
  `assistant_memory_large` event, and `GET /api/assistant` reports the store's
  file count and size in its `memory` block.
- **What that count does and does not tell you.** It reports accumulation: a store
  that grows is proof the container-side link is live, and one that never grows
  across many incarnations is worth investigating. It is *not* a liveness check —
  a store that already holds files keeps reporting them even if the harness stops
  reading the path (that path is the harness's own encoding of its working
  directory, which nothing promises).
- **Liveness is a separate field, and it comes from the container.** The entrypoint
  linker leaves a `.lmer-mount-link` record in the staged store saying whether it
  made the symlink and, if not, why; `GET /api/assistant` serves it as the `link`
  block beside the counts. That is what makes `files: 0` diagnosable: with
  `link.linked` true it means "linked, nothing saved yet", with it false the
  `detail` names the obstruction, and `link: null` means no incarnation has left
  the fact — a session image older than the marker, or a store nothing has used.
  The session's own log still prints `🔗 Linked <path> → …` or a `⚠️` line, and the
  record is that line made durable and machine-readable. The marker is not counted
  among the store's files.
- **`link.stale` says whether the record is *this* incarnation's.** Only a session
  that ran the linker rewrites it, so one whose image predates the marker — or
  whose memory directory could not be prepared — leaves the previous
  incarnation's answer in place. `true` means the record predates the running
  session and describes a link it did not make; `null` means the question cannot
  be asked (no record, or nothing running). Several harnesses can declare a
  memory path and share one store, and a success is never downgraded by a later
  pair, so `linked: true` means *something* linked it, not that everything did.
- **How it gets in, and why not more simply.** The host directory is bound at a
  staging path (`~/.lmer-mounts/assistant/memory`) and the container entrypoint
  symlinks the harness's own memory path to it. It is not bound at that path
  directly, because a container runtime creates a mount destination's missing
  parents **root-owned before any container process runs** — and the harness's
  memory path sits inside the per-session transcript mount, so a direct bind
  would leave claude unable to write its own session JSONL beside it (the
  `#293`/`#290` failure). The entrypoint makes the link as the container user,
  which leaves the whole parent chain owned by the account that writes it. A
  session image whose entrypoint predates that linker makes no link and keeps its
  memory per-session, which is the pre-existing behaviour.
- **claude reads it natively; other harnesses have to be told.** claude is the only
  built-in that declares a memory path, and the link is made from that declaration
  on every assistant spawn regardless of which harness the session runs — so an
  assistant running codex or pi does get the store mounted and linked, but neither
  has a memory feature that reads it on its own. What tells those sessions the
  store exists, and where, is the `orchestrate` taskdef; nothing else does.

## Chat file upload

Both chats — Ratchet's and any run's — take a file: drag it onto the composer,
paste it, or tap **attach** (which on a phone is the camera roll). It goes with
the message, and the message names the path the agent will find it at.

- **How it travels.** `POST /api/sessions/{id}/input` writes raw bytes to a PTY
  and has nowhere for an attachment, so the daemon stores the file host-side and
  bind-mounts the store into the container at `/home/developer/.lmer-uploads` —
  the same mechanism as the ask channel. The message that follows carries a
  `[lmer upload] …` line naming the container path, which is the agent's
  notification; nothing else announces one.
- **Where a worker's files land:** `~/.lmer/platform/logs/<session-id>.uploads/`,
  beside that session's transcript and PTY log, owner-only (0700, files 0600).
  **Nothing removes it** — not when the session exits, not when the run is
  forgotten. Retention is not implemented for any of the per-session directories
  (`.uploads`, `.ask`, `.transcript`), which is deliberate for the transcript and
  simply not done here; the earlier wording said this "goes when the session's
  other per-session state does", which read as cleanup that does not happen
  (!272 review). Deleting that directory by hand is safe once the session has
  exited. A run that wants to *keep* a file copies it into `uploads/` in its own
  run directory in the work repo and commits it — **the run's decision, not the
  platform's**: the daemon has no host-side checkout to write into, since
  `/work` is cloned inside the container.
- **Where Ratchet's land:** `~/.lmer/platform/assistant-uploads/`, one per host,
  like its memory store. It outlives every rotation and it is the assistant's to
  organise, rename and delete. Nothing prunes it.
- **Nothing is pushed anywhere.** An upload can hold whatever was on your screen,
  credentials included. It stays on this host unless a run deliberately commits
  it — and the work repo is shared with every developer using lmer, which the
  prompt fragment tells the agent in as many words.
- **What is accepted** is any file up to 8 MiB by default: screenshots, logs,
  zips, tarballs. Both are configurable (`LMER_PLATFORM_UPLOAD_TYPES`,
  `LMER_PLATFORM_UPLOAD_MAX_BYTES`, or the matching `config.json` keys; see
  [docs/LMER-CLI.md](./LMER-CLI.md)); the type list can narrow uploads to named
  types. The type is decided by the file's **bytes**, not its name: a PNG called
  `notes.txt` is stored as a PNG, and a narrowed list cannot be got past by
  renaming a file. Only images are shown inline; everything else is served back
  as a download.
- **How a file is named.** The stored name is a timestamp, then your filename
  with every character outside letters, digits, `.`, `_` and `-` replaced, so the
  agent can type the path at a shell. The extension has to be true of the bytes:
  an image, PDF or text file gets its own extension if the name lacks it
  (`notes.txt` holding a PNG becomes `notes.txt.png`, `notes.md` becomes
  `notes.md.txt`); any other file keeps yours (`backup.tar.gz`) and gets `.bin`
  only when there is none or it claims a type the bytes are not.
- **A session started before this shipped cannot be handed a file.** Its
  container has no such mount and nothing can add one, so the upload is refused
  with a sentence naming the restart rather than stored where nothing reads it.
  For Ratchet, **restart** in the chat header is that restart.
- **Whether the agent can *see* an image depends on its harness.** claude opens
  one; codex and pi are not equivalent here. The honest fallback is the mechanism
  itself — the file is on disk and the path is in the message, so an agent that
  cannot render a picture can still read a text file and act on a listing.
- **In the history.** An uploaded image is shown back in the chat pane, read from
  the store of **the session that received it** (`GET
  /api/sessions/{id}/uploads/{name}`) — a run's conversation spans every session
  it has had, so the pane resolves each thumbnail against the session whose
  transcript that turn came from rather than against whichever session is current.
  So opening the run later, on another device or after a resume, still shows the
  screenshot rather than a path. A file the store no longer holds — one a run
  copied out and deleted — leaves the path line and drops the thumbnail.

### Send Privately

**Private** (a lock), beside **attach** in both chats, is for a secret or other
private text (issue #510). In a narrow composer it is the lock alone, labelled
"Send privately". It opens an editor; what you type there never goes into the
chat.

- **How it travels.** `POST /api/sessions/{id}/private` with `{text}` writes the
  text to `<store>/.lmer-private/<session-id>/<stamp>-private.txt`, mode **0400**,
  in the same upload store and mount as attachments. The reply carries only a
  `reference`, and the composer sends that line as the message:
  `[lmer private] /home/developer/.lmer-uploads/.lmer-private/<session-id>/<name> — …`.
  The line has no content and no size. The route is operator-only, and its
  refusals never repeat the text.
- **Purpose (optional).** A short, non-secret label such as "GitLab deploy
  token" (`{text, purpose}`; one line, at most 80 characters, nothing that
  does not print: no control or format character, no lone surrogate). It goes into the line the session receives (`— private text for:
  <purpose> (this session only).`), so a session given several can tell them
  apart, and into the file name as a slug (`<stamp>-private-gitlab-deploy-token.txt`).
  The editor says it is not secret, because it is shown in the chat.
- **In the chat history** a send is one compact entry: a lock, "Private message
  sent: <purpose>", the time and "delivered". Once its session has ended it adds
  "removed with the session", which is inferred from the session being over
  (the platform deletes the directory then) rather than read from a record.
  The composer marks the record with `meta.private`; older sends are recognised
  by their exact reference-line shape. So is the harness's own copy of the line
  when the bus record is not in the read (a worker past the bus read window, a
  hub that could not be read, a session with no bus): untagged or behind
  `[platform · operator]`, it shows as the same entry. The match is made on the
  raw line before the credential scrub, which can rewrite the line, its purpose
  and its file name. Where only scrubbed text is kept, the verdict is kept
  beside it: the assistant archive stores the record with `meta.private`, and
  the transcript file scrubbed at a session's end keeps an `lmer_private` key on
  that turn, honoured only on a turn that still starts with the reference
  line's prefix and private path. Archive records written by an earlier version
  hold no raw line to match. However it is found, a purpose is shown as one line
  of at most 80 characters, cut when longer. The session still receives the full line.
- **Where it does not appear:** chat and comms records, the container bus, the
  fleet journal, assistant history and digest, Slack and Matrix, reference lines,
  filenames, previews, error messages and the daemon's logs. The attachment
  read-back route does not serve it, and `lmer-signal --attach` refuses a path
  inside `.lmer-private/` (a copy made elsewhere is not caught; see the next
  point).
- **What it does not cover.** Once the agent reads the file, the platform cannot
  keep its contents out of the harness transcript, terminal scrollback or
  captured tool output. The reference line and the uploads prompt fragment ask
  the agent to use the file in place (a `--password-file` style flag, or
  `"$(< FILE)"` inside the one command that needs it), never to print it, and to
  `chmod 000` the file once used. That is an instruction, not a guarantee, and code in
  the container runs as the same user as the file's reader.
- **Lifetime.** A session's private directory is deleted when its exit is
  recorded, clean or crashed, and the detector sweeps every 30 seconds for any
  session that is no longer live (an exit no daemon watched, a rotated assistant
  generation). Owner bits a run took away (`chmod 000` on the file, its
  directory or `.lmer-private/` itself) are restored before removal, on Linux
  and macOS daemons alike. Cleanup only ever acts inside `.lmer-private/`, and
  only on one the platform created (it carries a `.lmer-owned` marker), so an
  ordinary upload, or a folder the assistant named `private/`, is never touched.
  If the marker is deleted, a `.lmer-private/` holding nothing but session
  directories of `<stamp>-private.txt` files is re-marked and cleaned as usual;
  anything else in it keeps it foreign, and sends to that store are refused
  until it is moved aside.
  A failed delivery withdraws the file it had stored
  (`DELETE /api/sessions/{id}/private/{name}`).
- **In the editor.** The text lives only in the open dialog: never in the
  composer draft or browser storage, and cleared on send or cancel. A failed send
  keeps it for retry. The dialog belongs to the session it was opened for:
  - **Switching runs** unmounts the chat and the dialog with it, so nothing is
    shown. A store still in flight is withdrawn; a reference already in flight is
    delivered to the run the dialog was opened for, never the new one.
  - **A rotation of Ratchet starting**, or the session changing in place, closes
    an idle dialog with nothing sent. While it is sending, the dialog stays until
    the outcome is known and then says which it was: withdrawn before delivery
    (nothing sent), or delivered to the session it was opened for. That notice
    stays until dismissed, because the rotation one asks you to send again.
- **Same limits as attach:** the per-file cap applies, and a session started
  before uploads existed has no store and is refused.
- **A daemon older than the page** has no `/private` route, so the send fails
  with a 404 before anything is stored. The editor then says the daemon needs a
  restart rather than "Not Found" (see [Install and first run](#install-and-first-run)).

## Daemon load and degraded health

`GET /api/health` answers two different questions. `ok: true` means only that
the process answers. Whether it is answering *well* is in `load`, and
`degraded` with `degraded_reasons` summarise it. Alert on `degraded`, not on
`ok`: restarting a daemon that is slow but recovering loses its in-memory
state and fixes nothing.

Health runs its authentication, request binding and checks on two threads of
its own. Every other route authenticates and binds on a separate pool of 8, and
handles the request on the shared handler pool. So health still answers when
every handler thread is busy, or when every binding thread is stuck behind a busy
database, and then `load.pool` shows it.

| field | what it reports |
|---|---|
| `load.requests.waiting` | Requests that have arrived and not yet started a response. The health call itself is not counted. |
| `load.requests.oldest`, `oldest_read` | The longest-waiting request, and the longest-waiting GET/HEAD: method, path and `overdue_seconds`. A long-poll's own `timeout` parameter is subtracted. |
| `load.loop.lag_seconds`, `lag_max_60s` | How late the event loop wakes from a 1-second sleep, now and over the last minute. Blocking work on the loop shows here. |
| `load.pool.borrowed`, `total`, `waiting` | The threadpool the route handlers share. When `borrowed` equals `total` and `waiting` is above 0, requests are queueing for a thread. |
| `load.state_build.in_flight`, `last` | Fleet-view builds running now, and the last one's duration, finish time and per-stage `stages`. |
| `load.reconcile` | The project supervisor's last pass: `last_seconds`, the `interval_seconds` between pass starts (normally about 2), and `finished_at`. `running_seconds` is how long the pass now open has been running, or `null` between passes: a pass that never finishes shows here, since the interval only updates when the next pass starts. |
| `load.db_write_wait` | Waits for the projects database's write lock over the last minute: `count_60s`, `total_60s`, `max_60s`. |

`degraded` is true when any of these holds, and each one adds a sentence to
`degraded_reasons`:

- a read has been waiting 30 s or more past its own allowance;
- the event loop lagged 2 s or more in the last minute;
- reconcile passes are 30 s or more apart, or one pass has been running 30 s
  or more;
- the last fleet-view build took 30 s or more.

Writes never count: a spawn, a rotation or a rescan is slow by design. These
thresholds describe a condition and trigger nothing.

The daemon also logs, at WARNING:

- `platform_slow_request method= path= status= waited=`, when a request starts
  its response 5 s or more past its allowance. For `/api/state` the line carries
  the build's `stages`, so you can see where the time went.
- `platform_request_stuck method= path= waited=`, once per request still in
  flight 30 s past its allowance. This is how a request that never finishes is
  still reported.

Only the path is logged, never the query string.

### Shared fleet-view builds

Concurrent `GET /api/state` requests in the same project share a build that is
already running. A finished build is never reused. A request joins a running
build only if it started after the last write the daemon answered and after the
last mirror pull, and is less than 10 s old. Otherwise the request waits for
that project's next build, which starts when the running one finishes. Every
request that arrives meanwhile shares that next build, so a project has at most
one build running and one waiting. A refused write (any 4xx answer) changed
nothing, so it does not count as a write here. The mirror pull itself happens per request, before
any sharing, so only the request that wins the pull throttle waits on
`git fetch`.

At most 3 builds run at once. A request that waits 25 s without getting a build
is answered 503 with `{"detail": {"code": "state_busy", "retryable": true}}`
and `Retry-After: 5`. Nothing was changed, so it is safe to retry.
`load.state_build.flight` in `/api/health` reports how many builds are
`running` and `pending`, and how many requests are `joiners` waiting on one.

## Platform SQLite files

The platform keeps four kinds of SQLite file under `~/.lmer/platform/`:
`projects.sqlite3`, `ingress.sqlite3`, `timesheet.sqlite3`, and one
`assistant-history.sqlite3` per project. All run in WAL (write-ahead log) mode.

**Why WAL.** In SQLite's default rollback-journal mode a reader and a
committing writer exclude each other. A writer waiting for old readers holds a
lock that turns away every new reader, and every connection here waits up to
30 s for its lock. A run starting or stopping, with the disk busy, was enough to
queue the daemon behind one commit until plain reads failed with
`database is locked`. In WAL mode readers never block a writer and a writer
never blocks a reader; only writers still take turns.

**The switch.** WAL mode is stored in the file, so each file switches once and
stays switched. A connection that finds the file still in its old mode tries the
switch with a 1 s lock wait. If another connection is mid-transaction, the file
keeps its old mode, works as before, and the next connection tries again.

**Sibling files.** Each file in WAL mode has a `-wal` and a `-shm` file beside
it while any connection is open. A committed transaction may live only in the
`-wal` file until a checkpoint copies it into the main file. Never delete
those files, and never open, copy over or truncate a database file outside
SQLite while the platform runs. The platform itself never does: closing any
descriptor for the file would release the SQLite locks its own connections
hold, and another process could then delete a `-wal` still in use
(`disk I/O error`).

**Sync level.** `ingress` and `timesheet` run `synchronous=FULL`: every commit
reaches the disk before it returns. `ingress` holds mentions whose receipt was
already acknowledged to Slack, which does not redeliver them, and `timesheet`
holds stopped entries the UI has already shown as saved. `projects` and
`assistant-history` run `synchronous=NORMAL`, which skips the per-commit fsync:
a process crash loses nothing, and a power loss or OS crash can lose the last
commits. That saving applies only while other connections keep the file open.
Each store opens a connection per call and closes it, and the last connection
to close a file checkpoints the `-wal` file into the main file and fsyncs both,
at either level.

**Reads and writes.** Even in WAL mode, writers take turns: every
`BEGIN IMMEDIATE` waits for the writer before it and blocks the one after it.
So a call that only reads opens a read-only connection (`query_only`) and takes
no write lock. Thread-ownership bookkeeping writes only when an owner actually
changed. Code that adds a lookup should use the store's reader, not its write
transaction.

**Schema versions.** `projects`, `ingress` and `timesheet` record the schema
they built in `PRAGMA user_version` and build it only when that number differs,
so an ordinary call runs no `CREATE TABLE` or column check. Older releases ignore
the number and run their own `CREATE TABLE IF NOT EXISTS` setup on every
connection, so a file moves between releases in either direction with no extra
step. A file truncated to empty, or restored from a copy made before
versioning, has `user_version` 0 and is rebuilt on its next connection. A file
whose tables were dropped while its header survived still records its number
and is not rebuilt: a call that touches a dropped table then fails with
`no such table`. Set its `user_version` back to 0 and the next connection
rebuilds what is missing. Use Python's `sqlite3` module, as below for
`projects.sqlite3`; the `sqlite3` CLI is often not installed (the lmer image has
none):

```bash
python3 -c "import sqlite3, sys; sqlite3.connect(sys.argv[1]).execute('PRAGMA user_version = 0')" \
    ~/.lmer/platform/projects.sqlite3
```

**Backup.** Copying the main file alone while the platform runs can miss
committed data that is still in `-wal`. Take a consistent copy through SQLite
(`VACUUM INTO`, or the `sqlite3` CLI's `.backup`). `VACUUM INTO` creates the
copy with the process umask, not the source's 0600, so run it under
`umask 077`:

```bash
(umask 077 && python3 -c "import sqlite3, sys; sqlite3.connect(sys.argv[1]).execute('VACUUM INTO ?', (sys.argv[2],))" \
  ~/.lmer/platform/timesheet.sqlite3 /path/to/timesheet.sqlite3)
```

The copy must stay 0600 wherever it goes: these files hold timesheet entries
and received Slack mentions.

Once every platform process has stopped cleanly, the last connection has
copied the `-wal` file into the main file and removed it, and a plain copy of
the main file is complete. If a `-wal` file is still there, a process died
without closing: copy it with the main file, or use the command above.

**Deploy.** Stop the daemon and every listener and connector
(`lmer-slack-listener`, `lmer-matrix-listener`), then start them all on the new
release. Do not leave a process from a release before WAL mode running against
the platform directory: it opens the database files outside SQLite, which can
make another process delete a live `-wal` file (`disk I/O error`, with a risk
of corruption).

**Rollback.** Stop every platform process, switch each file back out of WAL,
then install the older release:

```bash
find ~/.lmer/platform -name '*.sqlite3' -exec \
  python3 -c "import sqlite3, sys; print(sys.argv[1], sqlite3.connect(sys.argv[1]).execute('PRAGMA journal_mode=DELETE').fetchone()[0])" {} \;
```

Each line should end in `delete`.

## Where things live

| what | where |
|---|---|
| platform state, logs, UI | `~/.lmer/platform/` |
| Ratchet's memory store | `~/.lmer/platform/assistant-memory/` |
| Ratchet's chat uploads | `~/.lmer/platform/assistant-uploads/` |
| a run's chat uploads | `~/.lmer/platform/logs/<session-id>.uploads/` |
| per-instance config (incl. service slots) | `~/.lmer/platform/config.json` |
| shared secret | `lmer platform secret` |
| per-session host log | `~/.lmer/platform/logs/<session-id>.log` |
| events ledger | `~/.lmer/platform/events.jsonl` |
| REST surface | `GET /api` (plain-text route index) |
