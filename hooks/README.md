# Rule Enforcement Hooks

Automated enforcement for development shortcuts that ensure rules are followed.

## Installation

```bash
./hooks/install.sh
```

This will:
- Install command wrappers in `~/.local/bin`
- Set up git hooks for commit/push enforcement
- Create tracking directories in `~/.claude`

## Commands

These optional host shortcuts are created by `hooks/install.sh`; container
sessions do not install them. In a container, read the installed rule directly,
for example `cat /Agents/global/rules/git.md`, or run
`cat /Agents/global/AGENTS.md /Agents/global/rules/*.md` for all rules.

### Basic Commands

- `rgr` - Read Global Rules with tracking
- `rgrpc` - Read rules and run COMMIT GATE checks
- `pc` - Please Commit with gate verification

### Focused Commands

- `rgr-git` - Git & version control rules only
- `rgr-test` - Testing rules only
- `rgr-code` - Code quality rules only
- `rgr-security` - Security rules only
- `rgr-docs` - Documentation rules only
- `rgr-ci` - CI/CD rules only
- `rgr-deps` - Dependency rules only

## How It Works

### Rule Reading Tracking
When you run `rgr` or any focused command, the hook:
1. Verifies rule files exist
2. Records timestamp of reading
3. Shows recent violations
4. Highlights critical sections

### Commit Gate Enforcement
The `rgrpc` command:
1. Checks rules were read recently
2. Runs tests automatically
3. Runs pre-commit checks
4. Shows all results
5. Records gate passage

### Commit Verification
The `pc` command:
1. Verifies COMMIT GATE was passed (<1 hour ago)
2. Checks for staged changes
3. Scans for potential secrets
4. Creates commit with your message
5. Offers to push if repo is on allow list

## Git Hook Integration

### Pre-commit Hook
- Verifies COMMIT GATE was passed recently
- Runs pre-commit if installed
- Blocks commits without gate passage

### Pre-push Hook
- Checks repository against allow list
- Blocks pushes to unauthorized repos
- Shows clear error messages

## Tracking Files

Located in `~/.claude/`:
- `last_rgr_timestamp` - When rules were last read
- `gate_passages.log` - COMMIT GATE passages
- `commits.log` - Commits made via pc
- `violations.log` - Rule violations (if any)

## SessionEnd Hooks

### chrome_agent_sweep.sh

Stops the captivus `chrome-agent` browsers **this session launched** — and
nothing else. Wired from `agent-files/claude/settings.json`'s `SessionEnd`
array as `bash ... || true`, matched to the terminal reasons
(`logout|prompt_input_exit|other`) because `clear` and `resume` fire while the
session carries on.

**Scope is the whole design.** captivus's registry is container-global
(`/tmp/chrome-agent/registry.json`) and its instance names come from the
working-directory basename, so every session in `/workspace` produces
`workspace-NN` and the registry cannot say who owns what. Sweeping it stopped
every browser in the container. Attributing by process tree does not help
either: Chrome is reparented to init the moment the launcher exits. So the
sweep reads a ledger written by `bin/chrome-agent-launch`, keyed by the
session's own harness process via `libexec/chrome-agent-session.sh` — ancestry
over *our* processes, which are still children.

Scoping alone is not enough, because captivus **reuses** instance names: it
hands out the lowest free `<dir>-NN` and `stop` frees it again, so a session
that stops its browser promptly (what the skill instructs) leaves a name a
later session then holds. The ledger therefore records `name pid starttime`,
and the sweep re-confirms that captivus still has that pid under that name and
that the pid still has that start time. A browser started with a bare
`chrome-agent launch`, or one whose identity cannot be confirmed, is
deliberately **not** swept: a leaked browser is bounded and visible, one
stopped out from under another session is neither.

Best-effort in every other direction too: exits 0 when `chrome-agent`, the
helper or the ledger are missing, re-validates every name before it reaches a
command line, and bounds each CLI call with `timeout` so a browser that never
answers `Browser.close` cannot hang session end. It is housekeeping for a
container reused across sessions — Claude does not block its exit on SessionEnd
hooks, and by the time it fires a run that leaked has already paid. Teardown
during a session belongs to the `chrome-agent` skill.

Tests: `tests/test_chrome_agent_sweep.py`.

## Lifecycle Stop Hooks

### codex_ask_guard.py

Installed for Codex through the image-managed
`agent-files/codex/requirements.toml`. In an interactive orchestrated session,
it waits while any `lmer-ask` question is open and uses Codex's native Stop
block to continue when the oldest unread answer appears. An answer already on
disk when Stop fires is handled immediately. The hook never reads answer text;
the continuation tells the agent to retrieve it with `lmer-ask wait`.

The managed policy pins Codex's `hooks` feature on. Channel errors, a settled
channel, repeated hook turns, non-interactive children, and the 3540-second
timeout all fail open.

### run_state_guard.py

Registered as a `Stop` hook in `agent-files/claude/settings.json` (after
`slack_reply_guard.py`). When the agent yields, it enforces two independent
nudges:

- **Run-state recording** - if the workspace shows real activity (feature
  branch, dirty tree, or unpushed commits) while the run's `phase`, `goal`,
  or `name` is still unset, the stop is blocked with the exact `work`
  commands to record them. Fires **once per session**.
- **Push before stop** - if the run dir in the work repo has uncommitted
  changes or commits its upstream lacks, the stop is blocked with a
  `work commit` nudge. Fires on every non-compliant stop, **capped at 3 per
  session**, so an environment where pushing genuinely fails cannot nag
  forever.

Kill switch: `LMER_RUN_STATE_GUARD` with `get_bool_env` semantics — unset or
truthy enables the guard; `LMER_RUN_STATE_GUARD=0` disables it. Fan-out
children (`LMER_FANOUT_CHILD`, set by `spawn-harness`) are skipped. Their
captured output is their last turn, so a block would replace it (#323).

The hook fails open: unreadable payload, git errors, `work` failures, or
sentinel/counter I/O errors all result in exit 0 with no output. It only
reads state and never mutates the run, the workspace, or the work repo.

### signal_guard.py

Registered as the third `Stop` hook in `agent-files/claude/settings.json`.
In an orchestrated session (`LMER_ASK_DIR` set), it blocks a stop once when
the turn shows an unreported milestone: a successful milestone-shaped command
in the transcript (the `_MILESTONE_PATTERNS` list —
`gitlab-review --create-mr`/`--review-file`/`--reply-thread`,
`github-review --review-file`, `work state set --status=complete`), a
`gate-push` result record, or a run record reporting itself complete, with no
signal-equivalent act after
it (a successful `lmer-signal` in one of its **milestone** forms — bare text or
`lmer-signal milestone`; its `note`/`post`/`ask` verbs are not signals; a newer
milestone on the session bus log (`LMER_COMMS_LOG`, falling back to a signal
file in the ask dir), but only when the transcript holds no signal of its own —
ordered evidence wins over a record with no position in the turn; or a newly
opened `lmer-signal ask` question). The reminder asks the agent to run `lmer-signal`; the hook **never
signals on the agent's behalf** — a signal must keep meaning a milestone. The
GitLab and GitHub post-review wrappers own their milestone instead: after the
review command succeeds they call `lmer-signal` directly. Signalling is
best-effort: no orchestrator channel or no installed signal command warns but
does not turn an already-posted review into a failed wrapper that a caller might
retry. A failed review exits with the review command's status and never signals
success. The transcript guard deliberately does not infer wrapper execution;
parsing command text cannot establish the post succeeded, and doing so produced
a redundant second-review reminder after the wrapper had already signalled.

Fires once per distinct milestone, capped at 3 per session via a `/tmp`
marker keyed on `LMER_SESSION_ID` and written atomically (a torn marker reads
as corrupt, which would disable the guard for the session). Kill switch:
`LMER_SIGNAL_GUARD` with `get_bool_env` semantics. Fan-out children
(`LMER_FANOUT_CHILD`) are skipped entirely — a `claude -p` child's only
output is its last turn, so a Stop block would replace the result its parent
is waiting for. Fails open on every error path, including a marker write
failure (which drops the nudge rather than risk an uncapped one).

Both channel-dir suppressors are bounded against baselines in the marker, so
one signal (or one long-lived open question) cannot silence every later
milestone in the session.

`gate-push` is not matched by command text (issue #706). The hook reads the
session's push result file (see `docs/GATE-PUSH.md`). A `pushed` record is
accounted for by a later `lmer-signal`, placed by its transcript timestamp; a
signal whose timestamp is missing or unparseable cannot be placed, so it does
not count. A `blocked` or `failed` record gets its own reminder that the push
did not happen, or did not complete. No signal clears it, because the hook
cannot read what the signal said. Only a later record for the same target (the
ref plus the push URLs the remote resolved to) does: a `pushed` record clears
it, a `failed` one replaces it, so retries owe one reminder, and a `blocked`
one replaces only a `blocked` one. A record without a ref is matched by any
ref to the same destination. A later record without push URLs (refused before
they resolved) never matches one that has them; without URLs on the earlier
record, the remote name decides. An open not-pushed
record takes the turn's one reminder ahead of any other milestone, and a
channel-dir signal does not silence it, though it still accounts for the
milestones a signal can clear. Each record is reminded at most once,
inside the session cap. As a result, a piped or backgrounded push that
was blocked no longer reads as completed work. A gate-push merely mentioned in
a brief, a heredoc or a `git add` path is not a push, and `/gate-push` (no
Bash `tool_use`) is seen.

Adding a milestone-shaped command to lmer means adding a row to
`_MILESTONE_PATTERNS` — the list is the single place the guard learns what a
milestone looks like, and
`tests/test_signal_guard.py::TestPatternsMatchRealCommands` pins each row's
flag against the real argparse parser (a row once named a `--post-review`
flag that no CLI has).

The list is known spellings, not a classifier: a milestone reached through a
slash command (which produces no Bash `tool_use` block), a subagent, or an MCP
tool is invisible, so silence from this hook means "nothing to report" rather
than "nothing happened".

## SessionStart Hooks

### standing_orders.py

Registered as `SessionStart` with matcher `compact` in
`agent-files/claude/settings.json`, and as `[[hooks.SessionStart]]` with
matcher `compact` in `agent-files/codex/requirements.toml` (issue #818). After
a compaction it writes the block that `GET /api/assistant/instructions/resend`
serves as SessionStart `additionalContext` JSON: a Ratchet's permanent and
temporary standing orders, every line of the operator's text quoted. Both
harnesses add it to the model's context as system or developer text. It is
JSON, not plain stdout, because codex reads stdout that starts with `[` as JSON.
When the platform cannot be read within 6 seconds in all (under the 10 s
the settings give the hook, whose output the harness discards if it kills it),
it writes the one-line pointer to `lmer-ctl orders get` instead. It never follows a redirect, so the credential
goes nowhere else.

It prints nothing unless all of these hold:
- the session is a Ratchet's (`LMER_SESSION_KIND=assistant`);
- it is not a fan-out child;
- the platform URL and credential are set;
- the process is the session's own harness: on claude, the activity hook's
  ancestry check; on codex, past any shells, the supervisor's child or the child
  of a `node` the supervisor started (`codex app-server` via the npm wrapper).

Stdlib only, always exits 0. pi gets the same block from
`libexec/pi-standing-orders.js`. See
[PLATFORM-QUICKSTART.md](../docs/PLATFORM-QUICKSTART.md#standing-orders-after-a-compaction).

## Testing

```bash
python -m pytest tests/test_hooks.py -v
```

## Customization

Edit the hooks to add:
- Additional validation rules
- Custom gate checks
- Integration with your tools
- Violation reporting
