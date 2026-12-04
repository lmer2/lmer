# People and grants

The operator sets up people once and gives each one grants. A grant says where
the person may mention the assistant and what they may ask it for. The platform
admits by grants: it decides who reaches the assistant, where and for which
project, and stamps each request with the person's scopes. Acting within that
stamp is the assistant's instruction. The daemon does not check the
assistant's calls against it, except for a handoff to another project (see
[Mentions](#mentions)) and a start past the person's [run limits](#run-limits).

Grants need [projects mode](PROJECTS.md). A host without it keeps the host allow
lists described in [Summon the assistant](ASSISTANT-MENTIONS.md).

## People

There is one people registry, the one [time tracking](TIME-TRACKING.md) uses. It
lives in `config.json` under `people` and `default_person`. Each person has a
key, a name, and Slack and Matrix ids.

Edit it in **Platform settings → People and access**:

- **Add by Slack handle or user id.** When the bot token has `users:read`, the
  daemon looks the handle up and shows the account Slack confirms (id, handle,
  real name) before anything is saved. Only the handle is compared. A display
  name never matches, because anyone can set theirs to someone else's handle.
- **Add by Matrix id.** Matrix takes the exact MXID (`@name:server`). The
  homeserver's profile confirms the account exists.
- **When a lookup fails** (no `users:read`, no such account, two members with one
  handle, transport unreachable), the card says why and opens the id fields so
  the operator can type the id.

**Time** on a person's row says whether time tracking counts them. A person
added here is not tracked until the operator turns it on, in the add form or on
their row. The first person listed is tracked. The person the control UI acts
for (`default_person`, or the only person listed) cannot be turned off. People listed before the switch existed stay tracked.
Turning it off keeps their grants, and Ratchet then refuses their time requests,
naming the operator. See [Not tracked](TIME-TRACKING.md#not-tracked).

Removing a person removes their grants, run limits and the runs they own
too, so nobody added under the key later inherits them. Their time entries
stay in the work repo.

A problem in the time settings turns time tracking off but leaves the registry
in use for grants. Only a problem in the `people` list itself empties it, and the
card shows that problem.

## Grants

A grant is a person, a place and a set of scopes.

| Place | Covers |
|---|---|
| any channel | every Slack channel and Matrix room the person can post in |
| a channel | one Slack channel or Matrix room, named by id, `#name`, link or alias |

Direct messages are not a grant place. See [Direct messages](#direct-messages).

**A grant reaches one project:** the one the conversation
[routes to](PROJECTS.md#channel--project-mapping) when a request arrives, or
General when it routes nowhere. A mention that lands in another project carries
nothing from the grant. That happens when the mention names another project, or
when the thread belongs to another project's run. A grant for a channel with no
route can be saved. The card warns that mentions there reach General, and the
grant follows the channel if it is routed later.

The operator can save several grants for one person. Their scopes add up within
a project.

## Scopes

| Scope | The person may ask the assistant to |
|---|---|
| `converse` | answer questions, and report the status of the place's project |
| `time` | start, stop and check their own time |
| `answer` | answer a run's ordinary questions |
| `steer` | direct live runs: follow up, relay, reorder, connect a thread, add files |
| `start` | spawn or resume runs |
| `lifecycle` | pause, hold, wind down, stop or forget runs |
| `operator` | pass the operator-only gates, in the run's own thread |
| `host` | everything the platform login can do, across projects, once unlocked ([not built yet](#unlocking-host): an unlock is enrolled, made, ended and audited, and lifts nothing) |

No scope includes another. The card offers presets that fill the scopes in:

| Preset | Scopes |
|---|---|
| Conversational | `converse` |
| Collaborator | `converse`, `time`, `answer`, `steer` |
| Full operator | every scope but `host` |

`host` is granted on its own and is never part of a preset.

## Mentions

Before the first grant is saved, mentions are admitted as before, by
`LMER_SLACK_DM_ALLOWED_USERS` and `LMER_MATRIX_ALLOWED_USERS`. Saving the first
grant switches admission to grants for good: deleting every grant afterwards
does not bring the lists back.

Once grants decide:

| The sender | What happens |
|---|---|
| is not in the registry, or has no grant anywhere | silence: no reply and no request. The daemon logs the ids and the reason, never the text. |
| has a grant, but none that reaches this place and project | one line in the thread naming the places they do have, and no request |
| has a grant that reaches this place and project | a request for that project, carrying the person and their scopes |

The assistant sees the request open with a stamp in the form workers see:

```
[slack · robin · authority=converse] Handle this request only in project …
```

Only that opening tag counts. Text that names a scope anywhere else counts for
nothing.

The stamp is what the assistant acts within, by its instructions. The daemon
checks the stamp in two places only: the handoff below, which never carries
more than the request held and is refused (`handoff_refused`) when that leaves
nothing, and [run limits](#run-limits), which a stamp carrying `operator`
skips. Every other call the assistant's own credential allows is not refused
because the requester lacks a scope.

When the assistant hands a thread to another project
(`lmer-ctl threads release --to`), the new request never carries more than the
request being handed on. It carries the person's scopes in the target project,
cut to the scopes that request already held:

- If that leaves nothing, the release is refused (`handoff_refused`) and
  changes nothing.
- The operator's own handoff is never refused this way. It is then stamped
  `authority=none`: the target may only reply in the thread to say it can do
  nothing for them.
- A thread with no person behind it is handed on unscoped, as before grants.
  That covers a thread a run or the operator claimed, and a request admitted
  before the first grant.

When a mention needs the sender to choose a project (it names two, names one
that does not own the thread, or the thread's ownership conflicts), the prompt
lists only the projects they reach from this conversation. If there are none,
they get the wrong-place line instead.

A refused request is never acted on, never handed off, and is listed only in the
operator's view of conversation requests. It keeps ids only: neither the message
text nor the channel backlog is stored.

## Run limits

The operator can cap how many live runs a person owns: one number for any one
channel, one for all channels and projects together. Set them under the
person's grants in **People and access**. An empty field is no limit, which is
where everyone starts; 0 means they may start none. **No limit** clears both.

- **Who owns a run.** The person whose request the assistant was handling
  when the run's session started. A resume for someone else's request makes
  the new session theirs.
- **What counts.** Every run of theirs whose session is still up, even one
  whose record says complete (waiting for a review, say). A run whose session
  has ended does not count; resuming it is a new start.
- **The channel.** The Slack channel or Matrix room the starting request came
  from. A request from a reply under the assistant's DM counts in that DM.
- **What is checked.** A start, resume or answer the assistant makes while
  handling a person's request, once grants are active. A request stamped
  `operator` is not checked, but its run is still theirs. Runs started from
  the control UI, from a shell, by the assistant with no request behind them,
  or by an answer sent through the legacy `lmer-matrix-bridge` (which acts with
  the operator credential) are neither checked nor counted.

At a limit the daemon refuses the start with 429 and starts nothing:

```json
{"detail": {"code": "run_limit_reached", "message": "robin has 3 live runs in total (limit 3).",
            "person": "robin", "limit": "total", "allowed": 3,
            "runs": [{"session": "s-…", "run": "<run key>", "taskdef": "develop", "target": "…",
                      "transport": "slack", "conversation": "C…", "project_id": "…"}],
            "elsewhere": 2}}
```

The channel limit is named first when both are reached. `runs` lists only the
counted runs in the request's own project, since that project's assistant sees
no other; `elsewhere` is how many more count in other projects. Those are wound
down from their own project or by the operator. A run whose registry entry was
set aside as corrupt is listed with `"entry_unreadable": true`. The platform
lost what it knew about that run, not that it ended, so it keeps counting until
the container runtime shows no container left for it. The next limit check, or
the next start recorded for anyone, then retires it and it stops counting. While the runtime cannot be
asked, it counts. Such a run cannot be wound down, having no entry to reach. If
its container stays, the operator stops or removes that container, or lifts the
person's limit. If the session registry cannot be read whole, the start is
refused with a plain 429 and nothing is counted until it can.

The assistant tells the person which runs count and offers to wind one down. It
may do that for a run the refusal listed even when the person lacks
`lifecycle`, then start theirs once that session has ended. It has no other way past a limit; only the
operator raises or clears one.

## Direct messages

DMs keep the host allow lists, even after the first grant:

- A reply under the assistant's DM is admitted only if the sender is on
  `LMER_SLACK_DM_ALLOWED_USERS` or `LMER_MATRIX_ALLOWED_USERS`.
- `lmer-signal dm` follows the same lists, as [COMMS.md](COMMS.md) describes.

Once grants decide, an admitted DM reply also carries the scopes the person holds
in the DM's project:

- every any-channel grant they have
- every channel grant whose channel routes to that project

A sender on the list with no scopes there gets no request and no reply. A DM
never gives more than the person holds in channels.

## Connected threads

A thread connected to a run follows grants too, on Slack and Matrix alike. For
each human post the connector asks the daemon who the poster is. Their scopes
are those their grants give in the run's own project from this thread's channel.

| The poster | What the run gets |
|---|---|
| has scopes there | the post, opening with `[slack · robin · authority=converse+steer]` |
| has none, in an ordinary connection | no relayed post; the connector logs it and downloads none of its files |
| has none, in a connection the operator made with `lmer-ctl threads connect --open` | the post, as `[slack · robin · authority=none]` or `[slack · unverified · authority=none]` for someone not in the registry; information only |

An operator-only question is answered only by a post from someone holding
`operator` there. A question the worker asked with a kind needs the scope that
carries it, as Ratchet's answer would: `steer` for `steer` and `scope`,
`lifecycle` for `lifecycle`, `answer` for `answer` and `confirm`. Any other
question needs `answer`. A reply that reads as the answer from someone without
that scope goes in as a message, and the thread is told once per question which
scope answering it needs.

The operator is a person here like anyone else: their own posts in a connected
thread are relayed, and answer operator-only questions there, only once they
hold a grant that covers the thread (`operator` for the gates).

The filter is on what is relayed, not on the thread. A worker that reads the
thread itself (`lmer-signal read`) sees every post there, unstamped; its
instructions say that once a thread's posts arrive tagged, it acts only on
those.

A run whose project is not the one the thread's channel routes to hears only
people whose grant covers every channel: a channel grant reaches only the
project its channel routes to. To hear people granted on that channel, route
it to the run's project, or connect the run to a thread in a channel that is.

Workers act on a person's post within its stamp, as they do on the
assistant's. When the daemon cannot be asked, the post waits for the next poll
rather than arriving without a stamp. The connector does not count it as a
failure; it logs each hold, and a warning once posts have waited five minutes.
A daemon that does not know the run's session holds posts the same way, and so
does a missing, empty or unreadable platform secret once grants decide. Before
the first grant, or with no projects database at all, threads work as they
always did: the connector reads that from the platform's own state first,
without preparing its schema, and asks the daemon nothing, so a stopped daemon
holds nothing.

**A limit: runs launched from a shell are not under grants.** A run started
with `lmer` in a shell has no platform session, so the daemon cannot tell which
project it belongs to. By the operator's decision, grants do not apply to it.
Its connector asks the daemon nothing and relays every human post in its
connected thread unstamped, as before grants. On Matrix,
`LMER_MATRIX_OPERATOR_USERS` still decides who answers its operator-only
questions. So anyone in the channel reaches a shell-launched run, grants or
not. Runs the platform starts are not affected.

## The host allow lists, before and after

| List | Before the first grant | After |
|---|---|---|
| `LMER_SLACK_DM_ALLOWED_USERS` | mentions and DMs | DMs only |
| `LMER_MATRIX_ALLOWED_USERS` | mentions and DMs | DMs only |
| `LMER_MATRIX_OPERATOR_USERS` | operator-only answers on Matrix | ignored, except in a shell-launched run's thread: the `operator` scope decides |

The People and access card and a line at daemon start say which of the set lists
still decide anything. `GET /api/health` carries only a little of it.
That is `true`, `false`, or `"unknown"` when the projects database cannot be
read; health stays live either way. Once grants decide, it also carries
`access.dm_only`, the set lists that now decide direct messages only, and
`access.host_stopped`, the people whose host codes are stopped until the
operator clears them.

The legacy `lmer-slack-listener` and `lmer-matrix-listener` processes are not
part of grants and keep their env behaviour.

## Unlocking `host`

`host` is a grant like any other, but it does nothing until its holder unlocks
it, and an unlock is short-lived.

**Enrolling.** In the People and access card, the key button on a person's row
starts enrollment. The daemon makes a 160-bit secret and the card shows it as a
QR code and as text for an authenticator app. The secret is saved only after the
operator types one code the app shows. It is kept in
`<platform state>/people-totp/<key>.json`, owner-only, never in `config.json`.
The chip on the row removes it; removing the person removes it too. Codes follow
RFC 6238 (SHA-1, six digits, 30-second steps, one step either side), and each
code works once.

**Unlocking and locking.** A person who holds `host` sends the bot a top-level
direct message whose whole text is their current code. The daemon checks it
before admission: it never becomes a request, never reaches the assistant or a
transcript, and the ingress store forgets the raw message once it is handled.
A DM whose whole text is `lock` ends the unlock at once. Anyone else's
code-shaped DM is an ordinary DM, ignored as before. The unlock ends at
whichever comes first:

- 30 minutes with no admitted request from that person, on either transport
- 12 hours after the unlock
- `lock`, which still works after their `host` grant is gone
- the operator removing or replacing their code, removing them, or changing
  their grants so that none carries `host`
- a daemon restart (unlocks are kept in memory only; the audit then shows an
  unlock with no end)

**Five wrong codes within 15 minutes stop that person's codes until the
operator clears the stop.** The stop does not lapse. During it a code is not
checked, so even a right one does not unlock. The stop and the count are kept
in the projects database, so a daemon restart clears neither. The count
covers wrong codes from both transports within the window. Only the operator
clearing a stop, or removing the person, restarts it; an unlock in between
does not. Codes from Slack and Matrix are checked one at a time, so two sent at
the same moment cannot both get past the stop. A code that cannot be checked,
because the projects database could not be read, is not counted: the holder is
told to send the next one. When the stop starts:

- the platform's event log gets a line
- every page of the control UI shows a warning naming the person
- the People and access card marks their row
- the holder gets a DM on their other transport telling them to ask the
  operator to clear it, when they have ids there and the DM allow list lets
  the bot message them

**If your codes are stopped**, ask the operator. Only the operator clears a
stop, with the button on your row in People and access
(`DELETE /api/people/{key}/host-stop`). Neither the assistant nor you can clear
it. Clearing it starts the count again. Removing the person clears it too,
so a key added again starts clean.

If the wrong codes were not yours, someone has one of your Slack or Matrix
accounts, but not your code. Re-enrolling does not help: it replaces a secret
the intruder never had. Neither re-enrolling nor removing the code clears a
stop. Before clearing, the operator should take the compromised Slack or
Matrix id off your person, or remove your `host` grant, until the account is
yours again.

Each wrong code is audited and sent to the holder. Resending a code already accepted is refused as already used: audited,
but not counted and not announced as a wrong code. A right code whose audit row
cannot be written unlocks nothing and is not checked again as a wrong one; the
holder is told so, and to send the next code in a minute. A request admitted later through a project-choice reply does not count
as activity for the 30 minutes.

**Visibility.** Each unlock, lock, lapse and other end, each wrong code, and each
stop and its clearing is a row in the `host_audit` table, written before the change it records, and shown
as Host audit in the People and access card (`GET /api/access/audit`: the newest
200 rows, with wrong codes held to their own newest 50 so they cannot push an
unlock out of view). Each is also written to the platform's event log and sent
to the person as a direct message on their other transport when they have ids
there and the DM allow list lets the bot message them. No message text is kept
anywhere. Removing a person removes their code and ends their unlock.

**What an unlock does** is not built yet: this release enrolls, unlocks, locks
and audits, but no check treats an unlocked holder's requests as the operator's.

The unlock DM reaches the daemon through its own Slack and Matrix ingress. A
host that runs the standalone `lmer-slack-listener` or `lmer-matrix-listener`
instead does not forward top-level DMs, so it cannot unlock. On Matrix with
`LMER_MATRIX_ROOMS` set, the DM room must be one of those rooms.

## Who may change them

People and grants change only through the operator credential: the settings
card, or the routes below with the shared secret. The write routes, and the
one-time code routes, refuse the assistant's credential whatever scopes the
request it is handling carries, `host` included.

Once grants are active, the assistant can no longer attach a Slack or Matrix id
to a person through `time/me`, because an id carries that person's grants. It
may still rename the asker's own entry.

Who may read `GET /api/access`:

- The operator reads all of it.
- An assistant reads only the grants that reach its own project, and none of
  the people's ids, so it can explain them.
- Connectors are refused.

A person added under a key that still has grants left over (from a hand edit of
`config.json`) starts without them. The operator's view lists such leftovers as
`orphaned_grants`.

## API

| Route | What it does |
|---|---|
| `GET /api/access` | people with their `track_time`, run limits and live runs, grants, whether grants are active, each env list's status, and `default_person`, whom the operator credential acts for (an assistant sees its own project's part, and no `default_person`) |
| `POST /api/people/lookup` `{transport, query}` | the account the transport confirms, or `lookup_<reason>` (operator) |
| `POST /api/people`, `PATCH`/`DELETE /api/people/{key}` | edit the registry (operator); `track_time?` turns time tracking on or off for the person ([Not tracked](TIME-TRACKING.md#not-tracked)) |
| `POST /api/grants` `{person, place, scopes, channel?}` | add a grant (operator) |
| `PATCH /api/grants/{id}` `{scopes}`, `DELETE /api/grants/{id}` | change or remove one (operator) |
| `POST /api/people/{key}/totp` `{}` then `{code}` | begin enrolling a one-time code (answers `{enrollment: {secret, uri}}`), then confirm it (operator) |
| `DELETE /api/people/{key}/totp` | remove a person's code (operator) |
| `PUT /api/people/{key}/limits` `{per_channel, total}` | set a person's run limits; `null` is no limit (operator) |
| `DELETE /api/people/{key}/host-stop` | clear a wrong-code stop on a person's host codes (operator; 404 `host_stop_none` when there is none) |
| `GET /api/access/audit` | the `host` audit rows, newest first (operator) |

Every write answers the whole `GET /api/access` view. The older
`/api/time/people` routes write the same registry.
