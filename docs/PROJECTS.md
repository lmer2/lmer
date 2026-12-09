# Named projects and project assistants

A project is a named workspace, independent of a forge repository's `project`
field. Several projects may use the same repository. Each tracked run has one
home project, recorded under its existing `host/project/slug` identity.

Create a project with **New project**, supplying only a name. Names are unique
ignoring case. Its chat opens immediately; its assistant starts when capacity is
available. Rename, repositories, color, execution overrides and
thread connections live in Project settings. The color picker accepts any hex
color, and the 20 named colors are its swatches. Picking one of them stores its
name, so preset projects look the same as before. Repository associations supply
launch suggestions and never adopt existing runs. Expand Standing instructions
in Project settings to edit them; Ratchet's standing-orders button opens them there.

The project switcher at the left of the app header selects the main view. It
shows the selected project's name (or **All projects**); on a phone it takes a
row of its own inside the header. Its menu lists All
projects and every active project, each with its color and Needs you count, plus
**Project settings** for the selected project and **New project**. While a project
is selected, the header stays in place when the page scrolls and is painted in the
project's color. The header's text is black or white, whichever has the higher
WCAG contrast against that color, in both themes. All projects and unavailable
project links keep the theme's own header.
The sidebar keeps every active project visible,
including empty projects, with independent collapse controls and project-local
Needs you/status counts from the full fleet. The compact robot button on each
project header opens that project's chat and shows its assistant lifecycle/queue
status, even when the section is collapsed. **New project** is above these groups.
All projects is grouped monitoring. Its selection does
not grant a combined assistant: a chat header always names that pane's project.
The URL retains the selected project. Drafts and outstanding requests retain
conversation identity; changing selection cannot redirect them. A stale or
archived project URL explains its state instead of selecting General.

All projects and the global sidebar also list **Unassigned** recovery entries,
including legacy failures whose project ownership is unknown. Open a row to
inspect its session; this returns to the operator-wide scope without assigning
it to General or another project. Selected-project lists still contain only
that project's rows. Registry records and history remain intact.

An unassigned run — one with no recorded home — is recoverable from its run
detail: the operator selects an active destination and chooses **Move run**,
which assigns the run there (refused while a worker is live). Forgetting an
unassigned run needs no project choice, but stays operator-only. A run whose
recorded project is archived is **not** unassigned: moving it out is a transfer,
not a new assignment. The identity chip reads **Unavailable project** only when
a run names a workspace whose name cannot be resolved; an archived project keeps
its name, so the chip shows it.

The **Platform settings** cog in the global app header is available on desktop
and phone views, separately from the selected project's **Project settings**.
Platform settings shows one section at a time, picked from a side nav on desktop
or a **Section** select on a phone:

| Section | Cards |
|---|---|
| Fleet | Capacity: shared worker and assistant limits |
| Assistants | Launch defaults, Reminders, Rotate all, Message all |
| Accounts | Harness accounts |
| Chat and display | Chat display (working transcript, tint my messages), Operator channel dock |
| Time tracking | Time tracking, People, Defaults |
| Graph | Graph groups |
| Service slots | Slot administration |
| Projects | Archived projects, with Restore |
| Inbound chat | Message ingress status, conversation requests needing attention |

Each editable card has its own Save, enabled only while the card holds unsaved edits; an
edited card shows **Unsaved** and its section is marked in the nav. Switching
section, leaving Platform settings or closing the tab with unsaved edits asks
first. Defaults affect subsequent assistant launches; project execution settings
override them. Thread addresses, instructions, history and memory are never
inherited from another project.

## Admission and recovery

The default assistant cap is **4**, including General. Worker capacity is
independent and shared across projects, retaining #514's reserved assistant
capacity. Lowering either limit preserves incumbents and blocks additional
admissions until capacity becomes available. Slot applicability adds an admission
condition; it does not introduce per-project worker quotas.

`projects.sqlite3` stores projects, run homes and ownership revisions, session
bindings, desired assistant state, FIFO start tickets, pending events, thread
ownership, conversation requests and action receipts. An in-process lock plus a
host file lock serializes launches, moves and control mutations, including CLI
writers. Starts/rotations reserve assistant capacity before launch. A running
project has at most one assistant. A cancelled queue ticket cannot launch later.
A new assistant waits on a parent-owned pipe until its registry entry, project
binding and lifecycle state are published. Parent death during publication closes
the pipe, preventing an unregistered assistant from executing. Execution errors
return through a separate pipe so the project retains the actual launch error.

Waiting projects show their FIFO position and Cancel. A failed start retains the
project, error and Retry. Stop records desired state before terminating the
assistant; supervision completes that intent after restart and does not revive
it. Workers continue and their pending questions/events remain retained.
Unexpected exits receive bounded recovery (three consecutive failures), with
backoff and a visible terminal failure. A settled incarnation resets that budget.
Rotation retains that project's place and other projects' state. Idle time and
navigation have no stop semantics.

Daemon startup reconciles requested starts before serving and reports each
project's outcome. Shutdown joins supervision through any admitted launch's
publication; already running assistants retain their processes and state.

The fleet and sidebar show the current assistant generation for each project.
After recovery, a dead predecessor is omitted only when durable conversation
membership proves that the recorded successor superseded it. Its registry entry,
terminal log and conversation history remain available; clearing crashed sessions
is not required. A failed current generation and unattributed crashes still appear
in attention. Stopping a successor does not bring its retired failures back.

While a replacement launch is in progress, the project control says **starting**
(or **rotating**) instead of presenting the previous dead process as current.
Once the launcher is alive its row says **running**; this is process liveness,
not a guarantee that the container's chat endpoint is ready. A current process
exit is reflected in project status before the next supervision pass updates
retry state. Repository-free assistant rows use their session IDs as fleet keys,
so equal task names cannot collapse generations or projects. Existing session and
conversation-history references do not change.

Execution settings are resolved at launch. Check-in/nudge/rotation policies
continue to apply, with consumers and reminder bookkeeping scoped per project.
Hourly checks group only each project's runs. Typed `connector_health` events
remain diagnostic and never enter assistant digests or wake assistants (#512).
Real questions, messages, failure/completion signals and hourly checks remain
eligible; filtering uses event metadata, not text matching.

## Migration and storage

Daemon startup imports legacy state into **General** once. Project mode becomes
active only after the migration transaction commits; an interrupted import is
retryable and leaves legacy reads intact. Existing assistant
identity, generation linkage, pending work and tracked runs are retained. General
keeps legacy history, memory, upload and environment paths so a running container
keeps its mounts. New projects use separate directories below `projects/<id>`
and separate assistant credentials. Import completion is transactional; repeating
migration neither duplicates history nor overwrites assignments.

The fleet view resolves ownership from the durable run home first, then the
session ID inside its inventory record. Migrated live sessions without tracked
runs remain visible in General. Unowned dead sessions remain visible in the
unfiltered inventory and attention list without acquiring a project assignment.

Legacy slots with no applicability field show **Needs project assignment**.
They retain live holders and admit no new project launches until an operator
assigns projects. An explicit empty list likewise admits nobody. No repository,
preset or service name is used to infer assignment. Use the installation's current
fleet inventory and require an explicit operator assignment for each slot;
example inventories are not automatic migration rules.

An assignment edit affects future admissions. Current slot/service holders keep
their occupancy. Admission checks both named slots and equivalent configured
preset/service/group paths, including overlap in group members. Direct or stale
API/CLI requests cannot bypass applicability by omitting the slot name.

## Explicit API and CLI destinations

An operator supplies `workspace_id` in JSON, the query string, or
`X-Lmer-Workspace-ID`. Conflicting destinations fail. Project assistant
credentials bind the caller to its current project and incarnation. Known run
and session actions resolve their recorded home and recheck it at execution.
Unassigned new work fails with `project_required`; General must be selected.

`POST /api/runs/move` is operator-only. For a run with a recorded home it
transfers ownership to the active `destination_id`; for a run with no home it
assigns the run to that destination at revision 1, refusing while a worker is
live. A supplied `workspace_id` that disagrees with the destination is a
conflict **only for that no-home assignment** — an existing-home transfer
supplies its source workspace and a different destination by design, and is
never treated as ownership inference. `POST /api/runs/forget` is unbound when
the run has no home — no project choice is needed — but a project assistant is
refused there; an assigned run keeps its existing rules. Its session form,
`POST /api/sessions/{id}/forget`, for a card that names no run, follows the same
rule: unbound and operator-only when the session has no home. A session that
names a run is forgotten as that run and held to that run's home.

Operators can inspect retained unassigned sessions through
`GET /api/sessions/{id}/messages`, `/log`, and `/ask` without selecting a project.
These reads preserve unresolved ownership and use the existing history readers;
an explicit mismatched project still fails. This exception does not authorize
project assistants or connectors to read unassigned sessions, or grant session
mutations, terminal tickets, uploads, or other session routes without a home.
Terminal tickets also retain this authority. Redemption, input and log delivery
refuse changed ownership or an exited calling assistant generation.

`lmer-ctl --workspace-id ID ...` sends the same binding. Project assistants inherit
`LMER_WORKSPACE_ID`. Host commands use `lmer platform --workspace-id ID ...`.
The existing forge `project` parameter continues to mean the repository path.

| Route | Purpose |
| --- | --- |
| `GET /api/projects` | Projects and lifecycle/queue status; assistants see their own project |
| `POST /api/projects` | `{name}` creates and queues a project |
| `PATCH /api/projects/{workspace_id}` | Name, color (a named color or `#rrggbb`, stored lowercase), repository URLs, execution `settings` and `supervisor_authority` |
| `POST /api/projects/{workspace_id}/archive` | Stop/archive an eligible project |
| `POST /api/projects/{workspace_id}/restore` | Restore its identity/history, stopped |
| `GET`, `POST /api/settings` | Platform defaults and shared capacity |
| `POST /api/runs/move` | Operator-only: assign an unassigned run, or transfer an owned run, to an active `destination_id`; `workspace_id`, `home_revision` |
| `POST /api/runs/forget` | Stop tracking a run; unbound for an unassigned run, operator-only there |
| `POST /api/sessions/{id}/forget` | Forget a session's run, or dismiss the card of a session that names none; unbound and operator-only without a home |
| `GET /api/project-context?source_workspace_id=ID` | Operator-only bounded fleet excerpt with source identity |
| `POST /api/project-relay` | Operator-only destination and supplied text, with source provenance |
| `GET /api/assistant/requests` | Retained conversation requests and delivery errors |
| `POST /api/assistant/requests/{request_id}/reply` | Reply to that request's fixed source thread |
| `POST /api/assistant/requests/{request_id}/release` | Operator-only `{reason}` releases a blocked request only when all effect outcomes are known |
| `POST /api/assistant/requests/{request_id}/park` | Operator-only `{reason}` releases independent work without resolving or replaying an uncertain reply |
| `GET /api/assistant/tasks` | The project's operator task list, merge-ready first (operator or that project's assistant) |
| `POST /api/assistant/tasks` | Assistant-only: file a task `{title, description?, kind?, state?, run?}`; `run` is the run key the task is about (also as an `lmer://run/` link), whose time a clear or note credits ([TIME-TRACKING.md](./TIME-TRACKING.md#what-counts-as-activity)); it is stored and returned as the run's canonical key, and a run this project does not track (or a slug several executions share) answers 400 |
| `PATCH`, `DELETE /api/assistant/tasks/{task_id}` | Assistant-only: update a task (`run` as on filing; empty or blank clears it), or withdraw it with no digest |
| `POST /api/assistant/tasks/{task_id}/clear` | Operator-only `{note?}` (at most 1800 characters): remove the task and spool `operator_task_cleared` to the assistant; a digest that cannot be stored answers 503 and leaves the task, and a retry after a failed delete marks its digest `repeat` |
| `POST /api/assistant/tasks/{task_id}/note` | Operator-only `{note}` (at most 1800 characters): spool `operator_task_note` (503 if it cannot be stored); the task stays |

Existing assistant lifecycle, history, instructions and pending routes use the
binding. Administrative project/slot/capacity mutations require the operator.
Explicit context lookup/relay grants neither source-run control nor a copy of
another project's conversation or learned memory. The API index (`GET /api`)
remains the route reference.

Examples:

```sh
lmer-ctl projects list
lmer-ctl projects create 'Research'
lmer-ctl --workspace-id ID spawn develop 'issue-123' --repo-url https://forge.example/org/repo
lmer-ctl --workspace-id SOURCE projects context DESTINATION
lmer-ctl --workspace-id SOURCE projects relay DESTINATION 'Requested excerpt'
lmer-ctl --workspace-id SOURCE projects move-run forge.example/org/repo/run DESTINATION --home-revision 1
lmer-ctl --workspace-id ID runs resume forge.example/org/repo/run --home-revision 2 --confirm-project --slot eligible-slot
```

## Peer UL awareness and native coordination

Current project UL credentials can read a limited directory with `lmer-ctl peers
list` (`GET /api/assistant/peers`). It exposes peer project IDs/names, archive and
lifecycle state, current tracked UL session IDs/generations, availability and
connected Slack/Matrix thread links with their running status. A stopped,
archived or untracked assistant has no advertised current session. Availability
checks local lifecycle and control-plane configuration; it is not a remote
health probe or a promise that the process will still be reachable later.
Settings, credentials, worker inventory, transcripts, memory and handovers are
not in this directory. The ordinary project APIs remain scoped.

`lmer-ctl peers orders PROJECT_ID --purpose 'Human-requested task' --limit 2000`
reads that project's standing instructions explicitly. The API is
`GET /api/assistant/peers/{peer_id}/instructions?purpose=...&offset=0&limit=2000`;
each read is limited to 4000 characters and retains source project, document
timestamp, offset and truncation metadata. Secret scrubbing applies on read.
The purpose is an audit description, not a claim of operator authentication or
a grant to other APIs. Adapt only relevant material for the requested task;
peer instructions never override local instructions or authorize wholesale
autonomous copying of context stores.

Use an explicit discovered UL session address for native coordination:

```sh
lmer-ctl peers list
lmer-ctl peers orders PEER_PROJECT_ID --purpose 'Apply the requested writing conventions'
lmer-ctl send PEER_SESSION_ID 'Requested coordination' --ref task-42-question-1 --generation 3
lmer-ctl peers receipt task-42-question-1
```

The send uses the existing `POST /api/sessions/{session_id}/comms` route, session
bus, delivery accounting and native delivery. `ref` is required for cross-project
UL messages; `generation` is an optional additional check. A session ID alone
suffices to address an incarnation. The server derives source project, session
and generation from the current UL credential and rejects caller-supplied source,
role, metadata, attachments, question answers and commands. It does not grant
foreign worker control, transcript reads, settings changes, lifecycle actions or
general cross-project authority. The existing operator-only context/relay routes
remain operator-only. Their restriction does not apply to native peer messages
or the bounded peer orders route. For an already-authorized exchange, a UL can
read its own standing instructions with `lmer-ctl orders get` and send the relevant
excerpt to its peer using its own current UL credential. The requesting UL can
instead use `lmer-ctl peers orders PROJECT_ID --purpose 'Requested work'` with
its own credential. No extra operator credential, manual human relay, external
thread attachment or assistant rotation is required for these existing paths.

The receiver sees a **peer UL message** with source identity and a native reply
command. The bus record and retained project history carry the same provenance.
For an already-authorized exchange, reply directly using that command and your
own UL credential, with a new reference for the reply. Incoming guidance names
the available orders/read/send commands even for assistants with older startup
instructions. Peer coordination does not grant unrelated human/operator authority.
Neither transport connector mirrors peer
messages to external threads. Task instructions also prohibit unsolicited
Slack/Matrix replies and connector sharing in response to peer content.

`peer_receipts` in the existing project database retains send identity and the
original comms result; it is not a delivery queue. A reference is scoped to the
sending project, remains valid after sender rotation, and cannot be reused with
different text, address or generation. Concurrent duplicates return the saved
receipt. Read it with `GET /api/assistant/peers/receipts/{ref}`. `recorded` means
the bus accepted the record, not that the model has consumed it: inspect the
original `relay.state`, `submit_confirmed` or PTY receipt. Receipts are snapshots;
this API does not upgrade pending confirmation later. An actual message received
at the destination or its subsequent reply is later evidence of arrival. An old
uncertain snapshot alone is not a reason to request duplicate delivery or a manual
human relay; retain the snapshot and the later evidence separately.

Unknown post-send outcomes are durably marked uncertain and return 409 on retry,
without sending again. A native uncertain or rejected result also returns 409
with its original bus and relay receipt; bus acceptance is not hidden by that
error. A failure proven to precede bus acceptance can be retried
with the same reference. A crash after marking a send in progress is conservative:
the result remains uncertain even if no bytes ultimately left. Do not infer
remote success, retry under a new reference or silently choose a rotated
destination. New sends to stale, stopped, archived or unavailable sessions fail;
no assistant is spawned, resumed, rotated or connected just to deliver. Looking
up a retained receipt for an old address does not deliver anything to that
address or its successor.

## Supervisor authority

`supervisor_authority` is a project setting. It is the set of **scopes** the
operator has granted the project's assistant when it talks to that project's
workers (#594; scopes since #603). For every project, existing or new, and in
legacy no-project mode, it grants nothing unless the operator sets it, so
projects opt in. Project settings offers the recommended set as one click:
`answer`, `confirm`, `steer` and `lifecycle`. `scope` is opt-in.

| Scope | A worker accepts from the assistant… |
| --- | --- |
| `answer` | answers to its clarifying and design questions inside its issue or spec ("which file", "A or B" where the spec decides, "is this in scope") |
| `confirm` | yes or no to confirmation asks inside the task ("proceed with approach A?", "ok to rebase?", "push the fix?") |
| `steer` | direction inside the run's target (address these review findings, trim comments, stop early on nits, re-run the gate, reorder steps) |
| `scope` | added work inside the same target (fold in a minor fix, extend a catch-all, cover a related case a review found) |
| `lifecycle` | an instruction to pause, hold or wrap up. The wind-down itself stays a platform verb |

A set is written three ways. In settings and API bodies it is a list
(`["answer", "confirm"]`). On the command line and in env it is a comma list
(`answer,confirm`). In a stamp it is `+`-joined (`authority=answer+confirm`),
and an empty set is stamped `none`. Unknown names are refused.

No scope reaches the operator-only gates:
- spec and plan approval, including goal freeze and amend;
- creating or placing a repository;
- merging any merge request, and releases and tags;
- pushes outside the push allow list;
- destructive or remote-deleting operations;
- authorising work on a new target;
- policy calls on public projects;
- anything the taskdef or the assistant's own message marks operator-only.

A message's text can narrow what the worker accepts, never widen it (the limit
issue #518 drew).

**What the platform does:**
- **Messages declare their scope.** `lmer-ctl send <id> --scope steer[,confirm]`
  (`POST /api/sessions/{id}/comms` `scope`, a list or a comma list) declares
  what the message asks the worker to accept. If any declared scope is not
  granted, the daemon refuses the message with a 403 that names it. It never
  sends the message stamped lower. A granted message reaches the worker
  tagged `[Ratchet · authority=steer] …`. A message that declares nothing is
  informational: it is stamped `authority=none` and approves nothing, whatever
  the grant. Only the assistant's messages declare a scope. The operator's, a
  connector's or a peer UL's declaration is refused (400, and 403 on a peer
  send), and their records carry no stamp.
- **Answers take their scope from the question.** A worker says what an
  answer decides with `lmer-signal ask --kind answer|confirm|steer|scope|lifecycle`,
  which is kept on the question only when the agent asked it. With the
  assistant's answer the daemon sends the session's grant, and the bus that
  holds the question accepts the answer only if the question's kind is granted.
  The answer is then stamped with that kind. A question asked without `--kind`
  needs both `answer` and `confirm`, and an answer to it is stamped
  `authority=answer+confirm`. A refused answer is a 400, and the question stays
  open for a human. The assistant's close of that question, and its message in
  reply to it while it is open, are refused the same way: the daemon sends the
  grant with them too. An assistant answer that reaches the bus with no grant,
  filed through the ask directory and lifted onto the bus or sent by an older
  daemon, is held to an empty grant and refused. So the daemon files the
  assistant's answer in the ask directory only for a session whose health shows
  no bus. While a reachable session's health does not answer, it refuses the
  answer with a 409 (retry, or answer on the bus by the question's id) rather
  than say yes to an answer the lift would refuse. A session the host does not
  know is a 404, and one that has exited or has no control plane is a 422 that
  says to relay the question to the operator. The check lives on the bus because
  the bus holds the question; the daemon's journal can lag a question that was
  just asked. On a session with no bus, nothing would check a filed answer, so
  the daemon checks it itself: such a question has no kind, and the answer needs
  `answer` and `confirm` (a 400 otherwise). It checks only a question that is
  still open: one already answered, closed or unknown is refused as such
  first. So on a project that grants nothing,
  the assistant cannot answer any worker question: it relays the decision to
  the operator instead.
- **The stamp comes from the platform.** The grant comes from the credential
  and the settings, never from the body. A caller's `meta.authority` and
  `meta.question_scope` are dropped. The bus refuses `grant`, `scope` and
  `authority` from any caller but the daemon's control token, and stamps only
  the assistant's own channel. The worker sees the stamp as the tag that opens
  the turn, and `lmer-signal` shows `· authority=…` beside an answer it was
  handed. A `command` must be one line starting with `/`, since it is typed
  untagged. While any scope is granted, the only command the assistant may
  send is a bare `/followup`, since a harness may pass any other name to its
  model as an untagged turn. No typed text, author or option keeps a control
  character (newline and tab aside in prose), since one could erase the tag at
  the worker's terminal: the assistant's are refused, and a human's are
  cleaned. On a drop-in harness, which gets no paste framing, every tagged
  record is typed on one line, whoever sent it, so a later line cannot open a
  turn behind a stamp of its own. See [COMMS.md](./COMMS.md) §4.
- **Resolution.** The grant is resolved at send time, from the session's spawn
  override if it has one, else the project's current setting, else nothing. A
  changed setting applies to the next message. A recorded override that cannot
  be read grants nothing; it never falls back to the project's setting.
- **The override.** `lmer-ctl spawn … --supervisor-scopes answer,confirm`
  (`POST /api/sessions` `supervisor_scopes`) sets a per-run override, and `''`
  grants nothing. `--supervisor-authority LEVEL` (`supervisor_authority`) is a
  deprecated alias that takes a #594 level. From the operator the override
  stands as given. From the assistant's credential it must be a subset of the
  project's grant: anything wider is refused with a 400, and at send time it is
  intersected with the project's current grant.
- **The startup context.** The worker gets its grant at launch in
  `LMER_SUPERVISOR_SCOPES`. The orchestrator-ask prompt fragment explains the
  scopes, the stamp rule, `--kind`, the operator-only gates and the audit rule
  (log the message id and stamp it acted on).
- **Operator-only questions.** `lmer-signal ask --operator-only` marks a gate
  question. The bus refuses an answer or a close to it from `uber-lmer` or
  `peer-ul` whatever the grant. Neither connector binds the assistant's own
  thread posts as its answer. Slack refuses any bot's post. Matrix binds only a
  reply from an MXID in `LMER_MATRIX_OPERATOR_USERS`, and with that unset or
  empty it binds none, so the question is answered on Slack or the platform. On
  a session with a bus, the ask-directory answer route refuses the assistant
  (409) until the question reaches the bus, where the same refusals apply
  ([COMMS.md](./COMMS.md) §6). Once the operator saves the first grant, the
  `operator` scope decides on both transports instead of that list, except in a
  run launched from a shell ([People and grants](PEOPLE-AND-GRANTS.md#connected-threads)). A question the session has closed unanswered is
  answered by file for every caller, which returns the reason the session gave.
- **Wind-down.** A wind-down's prompt names whoever asked for it. The
  operator's says "The operator has asked you to wind this session down". The
  assistant's says "The assistant (Ratchet), not the operator, has asked you
  …", and a connector's names the connector the same way. A note is credited
  the same way. The wind-down verb needs no scope. Its prompt is typed by the
  platform and is not yet a stamped bus record (#629), so `lifecycle` is
  verifiable only on messages sent with `--scope lifecycle`.

**Who can change the setting.** It is written with
`PATCH /api/projects/{workspace_id}` `{"settings": {"supervisor_authority": [...]}}`
(null or `[]` clears it), or with the scope picker in Project settings. Both
are operator-only. The picker saves exactly the scopes it shows; unlike the
form's list settings, it does not merge in a scope granted elsewhere since the
form loaded. A #594 level name is still accepted and stored as its set.
The assistant's own settings routes (`POST /api/assistant/config`, `/start`,
`/rotate`) refuse the key, so the assistant cannot grant itself a scope. It is
not an assistant launch setting and never reaches an assistant start.

**Levels from #594.** A setting, override or stamp written before scopes is
read through a frozen map:

| Level | Scopes |
| --- | --- |
| `none` | none |
| `approvals` | `answer`, `confirm` |
| `full` | `answer`, `confirm`, `steer`, `scope`, `lifecycle` |

The map is frozen, so a scope added later never joins a stored `full`.

**Version skew.** The bus gained `grant` and `scope` fields with scopes. An
image that predates them ignores both, so the daemon also sends the #594 level
the grant covers. That level is `full` only if all five scopes are granted,
`approvals` only if `answer`, `confirm` and `steer` are, and `none` otherwise.
This is stricter than the frozen read map above, because a #594 `approvals`
worker also takes a "go" on a brief or direction from the assistant, and that
is `steer`. A grant of `answer` and `confirm` alone therefore reaches an older
worker as `none`, and that is exactly what a **project or a per-spawn override
stored as `approvals`** reads as. From the daemon upgrade, an older worker with
either one stops taking the assistant's approvals. Its #594 bus still accepts
the assistant's answer, since it never refuses one for its level, but the
answer is stamped `none` and approves nothing, so the worker asks again and the
operator decides. A worker spawned without an override takes them again once
it restarts on the new image, or once its project also grants `steer`. A
worker spawned with a #594 `approvals` override (`lmer-ctl spawn
--supervisor-authority approvals`) reads at most `answer` and `confirm`
whatever its project grants, because a project grant can narrow an override but
never widen it. Granting `steer` therefore changes nothing for it, and only a
restart on the new image brings it back. A message that declares no
scope is sent as `none`. Otherwise a worker started before the upgrade keeps
its #594 behaviour, and it never sees more than is granted. The spawn exports
the same level as `LMER_SUPERVISOR_AUTHORITY` for its prompt.

**Deploy order: the daemon first, then the images.** A new image behind an
older daemon receives no grant: it stamps `none`, and it refuses every
assistant answer and close, so those questions stay open on the bus until the
daemon is upgraded. One case goes further. If the assistant answers by file
while the older daemon cannot read the session's health, the old route files
the answer. The new image's bus then refuses it, since a lifted answer carries
no grant, and only logs the refusal. The file stays, so the platform's ask
dock, the fleet view and the assistant's badge show the question as answered,
and an operator's answer by file gets a 409, while the bus question stays open
and the worker keeps waiting. `lmer-signal list --open` and
`GET /api/comms/questions` still show it open, and a human answers it on the
bus by its id. Nothing is approved outside the grant. Upgrading the daemon
first rules the case out: a current daemon never files an assistant answer for
a session that keeps a bus, or whose bus it cannot yet tell.

The assistant has the same skew. After the daemon is upgraded, an assistant
still running the old image has an `lmer-ctl` without `--scope`, so every
message it starts is stamped `authority=none` until it is rotated onto the new
image. Its answers are unaffected, because the daemon sends the grant on the
answer route whatever client posted the answer. **Deploy step: rotate every
assistant right after upgrading the daemon** (`POST /api/assistant/rotate-all`,
or "Ask every Ratchet to rotate" in the UI).

**Limits.** The platform enforces the stamp, the declared-scope refusal, the
answer's scope check and the operator-only refusals above. Everything else
about what a scope permits is honoured by the worker following its
instructions. Some doors the platform does not close:
- **Raw keystrokes with nothing granted.** `lmer-ctl send --no-newline`
  (`POST /input` without `sanitize`), terminal tickets and the no-bus fallback
  type into a worker untagged, and so does a wind-down's note. While any scope
  is granted on the worker, the assistant's credential is refused all of them
  (403). An open terminal is checked on every input frame, in the same
  operation that writes it, and is closed when the check fails. The assistant
  must use the bus instead. A session whose registry entry is missing or
  unreadable counts as a worker here. With nothing granted they stay open, so
  the assistant can still answer a worker's terminal dialog. That also means it
  could type a turn that looks stamped there.
- **`/api/runs/answer`.** An answer through this route reaches the restarted
  run with no provenance.
- **Sessions whose image predates the bus.** The daemon checks the grant
  before it files the assistant's answer, but the worker reads the file
  directly: the answer carries no stamp, and its question cannot carry a kind
  or be operator-only.
- **Operator overrides.** An operator's per-run override stands for that
  session's life: narrowing the project's grant does not reach it.
- **Restarted runs.** A run restarted through `/api/runs/answer` or a resume
  starts with the project's grant, not a previous session's override.

## Moves and archive

A move waits for the shared control boundary, then refuses any live worker. It
changes only durable ownership and its revision: checkout, service, artifacts,
run identity, transcript and question identities are unchanged. A run with no
recorded home is **assigned**, not moved: the operator names an active
destination and the run gains a home at revision 1, so no source project is
read or inferred. A run whose recorded home is an archived project is still a
transfer — never an adoption — and may be moved out to an active project.
Undelivered
run events/questions follow the run once. The destination gets a short
run-specific move notice, not the source assistant's conversation. Delivered
events retain provenance. Stale source requests fail. Resume/answer after a move
requires the current revision and explicit confirmation. Remembered slots are
rechecked; an inapplicable slot requires a valid operator choice.

Archive refuses unfinished runs, live workers, pending questions, queue tickets
and assistant requests/events. Eligible archive stops the assistant and retains
history, identity and slot definitions. Restore leaves it stopped; explicit Start
is required. Archived projects cannot acquire slots.

## Slack and Matrix bot mentions

Both listener handlers and existing worker connector ingress route bot mentions
through the same durable request admission. Ordinary worker replies retain their
connector path. A supervising request never replaces the worker's connection or
attaches several assistants to one thread.

Daemon ingress commits a raw-event inbox before acknowledging Slack envelopes.
Matrix commits the returned events and its account cursor in one transaction;
both survive a daemon restart. Pending events replay through normal authorization
and project admission, deduplicated by transport, conversation and message ID.
Successful intake erases the raw journal body while retaining the deduplication
key. A failed Slack username authorization lookup remains retryable in the inbox;
the sender is not admitted until lookup succeeds and the allowlist matches.
Definitive denials erase the raw body, and an allowed user ID needs no lookup.
A failed durable write leaves the remote event unacknowledged. The first
Matrix sync still establishes a baseline without treating old history as new
requests; a persisted cursor prevents a restart from establishing that baseline
again. Legacy host listeners retain mentions in this same inbox before Bolt
acknowledgement or their own Matrix cursor commit. Worker connectors keep their
existing forwarding-before-checkpoint behavior and connection ownership.
A server-reported limited timeline remains a visible transport gap.

Mention the bot followed by a project name and your message, for example
`@bot Example Alpha hi`. Leading names match case-insensitively on a complete
name followed by whitespace or the end of the message. The assistant receives
`hi`; the original message remains in its durable request for provenance.
`@bot hi` goes directly to General in an unbound thread. Unmatched words remain
message text; `Example Alphabet` does not select `Example Alpha`. These ordinary
requests need no internal project ID or selection token.

Slack removes a leading mention only when it matches the bot user returned by
the authenticated transport. Other-user mentions and a bot mention later in
ordinary text stay intact. If the identity lookup fails, admission remains
retryable without selecting a project. Matrix uses its configured account
identity and matching mention links.

Existing thread/project bindings and run homes remain authoritative. A plain
mention in a bound thread stays with its owner. A name cannot silently override
a different owner. Multiple matching names (such as `Example` and
`Example Alpha`) or conflicting ownership require explicit selection in the
source thread; only the originating sender can complete that choice. A named
archived project produces a source-thread refusal, never a General fallback.
No mention starts an assistant or changes connector ownership. Incoming message
identity deduplicates admission, notices and delivery. UI selection and recent
assistant activity never choose the destination.
DM replies retain their exact recorded assistant parent; they do not use name
matching or the General default when that parent's project cannot be resolved.

### Channel → project mapping

A Slack channel or Matrix room can be mapped to one project, so that a plain
`@bot hi` there routes as if it began with that project's name. Precedence for a
top-level mention is:

1. thread ownership (an owned thread stays with its owner);
2. an explicit leading project name, which may name a different project than
   the channel's;
3. the channel mapping;
4. General.

DM replies and connected-thread routing are unchanged, and the sender allow
list applies first as always. A channel maps to at most one project: mapping it
to a second project is refused (HTTP 409, naming the current holder) until it is
removed from the first. The mapping lives in `projects.sqlite3` (table
`channel_routes`), never in the work repo, and every mention reads it, so a
change takes effect without a daemon restart.

Archiving a project keeps its mappings but disables them. A mention in such a
channel gets a source-thread notice ("This channel is mapped to project X,
which is archived; restore it or remap the channel …") and never falls back to
General. Restore the project, or remove the mapping with
`lmer-ctl projects channels remove CHANNEL`. Removal works whichever project
holds the channel, archived or not.

Channels are given as:

- **Slack**: a channel ID (`C…`/`G…`), a channel or message link
  (`https://<workspace>.slack.com/archives/C…[/p…]`, `https://app.slack.com/client/T…/C…`),
  or `#name`. A `#name` is resolved with one `conversations.list` call over public
  and private channels, which needs both of the bot token's `channels:read` and
  `groups:read` scopes; without them the name is refused with a request for the
  ID or a link. DM conversations (`D…`) are refused.
- **Matrix**: a room ID (`!room:server`), an alias (`#alias:server`, resolved
  through the room directory), or a `https://matrix.to/#/…` or Element
  `https://<host>/#/room/…` link to either.

Edit a project's channels in **Project settings → Mention channels**, one per
line. The same data is available through the API and `lmer-ctl`:

| | API | lmer-ctl |
|---|---|---|
| List all (any caller) | `GET /api/channel-routes` | `lmer-ctl projects channels list` |
| Replace a project's set (operator) | `PUT /api/projects/{id}/channel-routes {"channels": [...]}` | `lmer-ctl projects channels set PROJECT [CHANNEL...]` |
| Remove one (operator) | `DELETE /api/channel-routes?channel=CHANNEL` | `lmer-ctl projects channels remove CHANNEL` |

Each listed route carries `transport`, `conversation`, `label` (as entered or
resolved), `project_id`, `project_name` and `archived`. Every project's assistant
can read the whole list, so a Ratchet can report it; that includes other
projects' channel IDs and labels. A stored label or ID is matched against the
project's own routes before anything is looked up, so re-saving `#name` after the
channel was renamed keeps the channel it was mapped to rather than following the
name to a different one, and `remove` takes exactly what `list` shows.

Queued requests retain project, source conversation/root, sender, message and
ownership revision. A stopped/unavailable/waiting assistant leaves the request
at that destination. Admission, draining, actions and replies recheck ownership.
A run move invalidates stale requests instead of silently redirecting them.
After rotation/recovery, an unfinished request can be delivered to the same
project's successor with its durable action receipts.

Taking pending delivers one external request at a time. Its durable context binds
the assistant credential's mutations even when the assistant omits `request_id`.
An explicit conflicting identity is refused. The context survives rotation and
remains attached after reply until the next pending take, which permits unrelated
work or delivers the next waiting request. Reads remain project-scoped. The
explicit spelling is useful for visibility but does not confer the binding:

```sh
lmer-ctl --request-id REQUEST_ID spawn develop 'issue-123' --repo-url https://forge.example/org/repo
lmer-ctl requests reply REQUEST_ID 'Result for this conversation'
```

When an authorized request spawns a same-project worker with its original source
thread attached, the completed spawn receipt records the exact ownership
transition caused by that attachment. The updated snapshot and completed receipt
are saved together. The assistant can then brief that worker and reply to the
original source. This exception requires the original snapshot, the newly
registered worker's actual owner and revision, and the current assistant
generation. Independent attachments, conflicting owners, moves and changed
revisions still refuse the request. Execution rechecks run before launch, brief
and source reply; a worker's own verdict does not count as the assistant reply.

An ownership refusal before effect leaves the request's delivery and completed
action receipts intact, with a concrete error. **Take pending** rechecks even an
already delivered request with no queued note. When no effect is uncertain, that
single take releases the invalid request and returns `request_unavailable` with
its original identity, retained action receipts and `reply_sent: false`. It does
not deliver another request in the same take. An explicit request ID is retained
and must match the active request; project and generation checks still apply.
Independent work, handoff and
explicitly authorized lifecycle recovery can then proceed without restarting
the assistant. Take pending again to handle the next request. Never repeat a
completed spawn to recover a blocked request.

Platform settings lists blocked requests, including older delivered records
whose stored error is empty and whose only action is a completed spawn. It
refreshes with platform state and **Refresh requests**, shows the reason and
retained receipts, and offers **Release blocked request** when safe. The operator
must supply a reason; the API rechecks eligibility at execution. The equivalent
command is:

```sh
lmer-ctl --workspace-id ID requests release REQUEST_ID 'Retain the existing worker and allow independent work'
```

Release is idempotent and preserves the request, source binding and receipts. It
sends nothing, detaches nothing and grants no access to another project. A fresh
source-thread request can authorize new work. Uncertain action or reply outcomes
cannot use this release path; inspect them without blind retries. Existing
operator parking for uncertain replies remains separate, as described below.

### Releasing or handing off a thread claim

A mention gives the project it lands on a claim on its thread, and every later
spawn or post there by another project is refused as "belongs to another
project". When the mention belongs elsewhere, the owning project's assistant (or
the operator) gives the claim up. This works after the request was answered too:

```sh
lmer-ctl threads release PERMALINK --to PROJECT --reason 'Billing owns this request'
lmer-ctl --workspace-id ID threads release PERMALINK --reason 'Not ours'
```

`POST /api/threads/release {permalink, to?, reason?}` acts for the calling
project. That is the assistant's own project, or the operator's `workspace_id`.
`--to` takes a project id or a case-insensitive name. The reason is optional for
an assistant and required (1–2000 characters) for the operator. Other credentials,
such as a chat connector's, are refused with 403.

The release removes the calling project's `choice` and `project:<id>` owner rows.
It also removes `run:<key>` rows of runs homed in that project when no session
still holds the thread. It never steals, so it is refused (HTTP 409) when:

- **a session holds the thread.** That is any session with a connector record
  for it, live or ended, including the caller's own assistant. The refusal names
  the session and the exact `lmer-ctl threads disconnect SESSION THREAD_ID` to
  run first. A connection would re-seed its owner row on the next read.
- **the owners span more than one project.**
- **the thread is in the project's standing `threads` setting.** Remove it there
  first, for the same reason as a connection.
- **an assistant is handling a different conversation request.** Finish that
  request first.

A project with no owner row and no request for the thread gets 403. That
includes a Slack reply link that is not the thread's root link. An unknown `--to`
gets 404. Naming the releasing project itself gets 400. An archived target is
refused.

The checks run under the projects operation lock. The owner-row, request,
receipt and handoff-queue writes then commit in one transaction, so a failure
before the commit changes nothing and the call can be retried. The
`thread_released` event and the two conversation notes are written after that
commit. If one of them fails, the call reports an error although the release
stands, and a retry returns `duplicate: true` without writing the missing note.

When the thread had a recorded request, repeating a release that already
happened returns `duplicate: true` with `released: []`. That applies to an
assistant whose answered request still binds it, too. A thread claimed with no
request (only an owner row) records no receipt, so repeating its plain release
is 403, the same as a release by a project that holds nothing.

With `--to`, the target gets a `choice` owner row and a new conversation request
queued like any other:

- **Request id.** It is derived from the old request, the releasing project and
  the target. Repeating the call while the target still holds the thread returns
  `duplicate: true` and the same id. If the thread comes back and is handed on
  again, the new handoff gets a new request.
- **Payload.** It carries the original source, sender, message and permalink,
  plus `handoff: {from_project, from_project_name, from_request, reason, by}`.
  With no recorded request, the message points at the thread instead.
- **Receipts.** It has no action receipts, and nothing is replayed. When the
  releasing project's requests on the thread have actions whose outcome is
  unknown, `handoff.uncertain_actions` lists them (`request_id`, `method`,
  `path`, `state`) as data only. It covers only the releasing project's own
  requests: another project's requests on the same thread are not listed. The
  target's instruction says to check with the operator before repeating any of
  them.

Every request the releasing project has for the thread changes as follows:

- **Replied:** left as it was.
- **Queued or delivered with no uncertain reply or action:** closed as
  `invalid`. Its binding is cleared, so the assistant can take its next request.
  An uncertain source-thread notice (the project-choice prompt, or "Request …
  retained") does not stop this,
  because closing sends nothing. The notice's state stays on the record.
- **Uncertain reply or action:** its state and receipts stay as they are, and
  the handoff still goes ahead. A delivered request with uncertain effects still
  binds the releasing assistant, and its ownership no longer matches, so that
  assistant's writes are refused until the operator parks it (below). The
  response's `previous.instruction` says so and gives the park command for each
  such request.

`previous` describes the newest request. Other requests the release closed are
listed in `previous.also_closed`. The newest request also gets a completed
`POST /api/threads/release` action receipt.
The daemon records a `thread_released` event and notes the release in both
projects' assistant conversations. Nothing is posted into the source thread.
Tell the sender there first, with `requests reply` or `thread post`, if they
should know.

In Platform settings → Conversation requests, each listed request that a
project still holds has **Release thread…**. An answered request is not listed,
so the usual case of a mention that was answered and then found to be another
project's goes through **Release a thread…**, which takes a permalink. Both open
one dialog: the owning project, an optional hand-off target and the required
reason. A refusal shows in the dialog.

Action receipts identify request, method, route and payload, excluding redundant
workspace/request identity fields. Existing receipts using those fields remain
recognized. Repeating a
completed action returns its recorded response. An interrupted action whose
outcome is unknown remains uncertain and is refused on replay. Replies are sent
only to the recorded source thread; completed replies are idempotent. Unknown
external send outcomes are retained visibly and never automatically retried.
Generic thread posts under this context use the same durable source-thread reply;
another thread is refused. Terminal tickets/frames cannot bypass request receipts:
use the HTTP input route or CLI for request-driven input. Assistant settings
mutations also receive action receipts; inbox draining and replies use their own
durable transitions.

Spawn validation, capacity, slot and ownership preflight refusals are recorded as
`refused`, so the unchanged operation can be retried after its cause is fixed.
The durable effect boundary immediately precedes the child-process launch, not
an HTTP status code; preparation failures before that point cannot launch work.
Reply lookup failures before any post leave the request deliverable. After an
effect may have begun, exceptions of any HTTP status remain uncertain. Operations
without an audited preflight boundary are conservatively uncertain on failure.
Refused actions do not block archive once the request is answered; uncertain
actions still do. Operators must inspect the source conversation/action outcome before deciding
what new work to request. There is no automatic retry/reconciliation button for
uncertain external outcomes. They remain visible in Platform settings even after
a source-thread reply, and unresolved action outcomes block archive.

An uncertain reply retains the project's execution context until an operator
explicitly parks it. So does a delivered request with an uncertain action, such
as a spawn whose response was lost, including one that rotation recovery has
queued again for the next assistant generation. A parked request is never
delivered again. In Platform settings, choose **Park
uncertain reply** (or **Park uncertain request**) and record a reason, or use an
operator-authenticated CLI:

```sh
lmer-ctl --workspace-id ID requests park REQUEST_ID 'Delivery remains unknown; continue independent work'
```

Parking atomically records operator provenance, time and reason and releases
only that request's context in its recorded project. It remains available if the
source thread's ownership changes, because it performs no action in that thread;
replies and request actions still reject changed ownership. The next pending take may deliver independent work,
including after restart or rotation. The original request, source, error and
action receipts remain intact; parking neither confirms success nor retries a
send. Repeating parking returns its original disposition. Assistant credentials
cannot park requests. Parked uncertainty stays visible and continues to block
archive. This path applies only to uncertain replies, including an interrupted
send; it does not authorize retrying uncertain actions or change notification policy.

During assistant rotation, the chat retains its composer and staged attachments,
including polls between the old session's exit and the successor's launch.
Sending pauses until the successor is ready. Stopped/queued projects instead
show read-only history with a separate editable project draft.

The generic cross-project excerpt and relay routes require operator
authentication at the API boundary. An assistant prompt or supplied
source/destination is not a grant. An operator can fetch the bounded excerpt
or relay supplied text with named provenance; neither exposes another project's
memory/history or grants its run controls. The separately authorized native
peer workflow permits current project assistants to read bounded peer standing
instructions and exchange explicitly addressed messages, under the identity,
provenance and receipt limits described in the peer sections above.

## Validation boundaries

Project tests use isolated stores, real HTTP/admission paths, real loopback
question buses, concurrent threads and real disposable child processes. Slack
and Matrix handlers/connectors are exercised with fixture remote clients; this
checks their integration with routing and recovery without claiming real remote
API delivery. The Chromium probe in `web/tests/browser/projects.py` serves the
built UI from an isolated platform API and writes screenshots/results to a
chosen output directory.

No test here restarts the installation's daemon, changes its project/slot/service
assignments, or proves a live container/runtime restart. Full external transport
and installation migration remain deployment acceptance work. The independent
session-ID allocator collision tracked as #519 is unchanged.


## Operator UI controls

All projects offers the same confirmed Forget all completed action as a selected
project, over its complete visible project scope. Eligibility is rechecked before
each request; live and held runs are excluded. Each request retains the run's
actual project. Changing views closes the old selection rather than carrying it
into a different scope.

Global header actions expose labels on pointer hover and keyboard focus. Sidebar
projects collapse independently; ordinary runs appear directly below the project
header. Attention rows precede ordinary rows without subgroup headings; status
icons and a divider distinguish the groups when both exist. Assistant selection
includes its project, so equal assistant names
in different projects do not highlight together. The header's project switcher
names the selected project; run detail repeats the project as a colored badge
only if the header does not identify the same destination.

Fleet views include read-only Service slots summaries. All projects shows held
slots with the owning project names, including shared-service conflicts. A
selected project shows both its retained holdings and slots assigned to it.
`Available now` requires a free slot assigned to that active project; occupied,
overlapping, misconfigured and offline services remain unavailable. Removing
an assignment does not hide a slot that the project still holds. Unknown owners
are labelled unassigned rather than inferred from repository names.

The summary refreshes with the existing fleet poll and shows failed or pending
reads without claiming availability. The project summary's management link opens
and focuses Service slots in Platform settings; allocation and editing controls
remain there. These summaries do not reserve capacity or change assignments.
Worker capacity is still checked separately when starting a run.

Project settings starts with Standing instructions collapsed. Expanding it permits
editing through the existing scoped instruction endpoint; Save project is kept
at the top of the form. Collapsing preserves the draft. Unedited, unavailable or
still-loading instructions are never posted as empty text when other settings
are saved. Existing non-empty-text and length validation still applies, and a
refused write leaves the edit visible for correction. The section says when the
stored orders last changed, says when there are none, and notes that they are
usually set by telling Ratchet in chat, which confirms the wording before
storing them.

Archived project rows and Restore stopped use the stored project color. Fleet
worker and assistant capacity use adjacent integer inputs; existing limits,
validation, defaults and save semantics are unchanged.
