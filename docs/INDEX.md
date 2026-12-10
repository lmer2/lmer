# Documentation Index

For named workspaces, project-bound routing, capacity and General migration, see
[Projects](PROJECTS.md).

This directory contains comprehensive documentation for the LMER (LLM Environment Runtime) project. Each document covers a specific aspect of the system.

## Documentation Files

### [HOW-LMER-WORKS.md](./HOW-LMER-WORKS.md)
**How lmer works**

A one-page, end-user tour of every component and how they interact, in
small mermaid charts: the big picture, the life of one session, the work
repo as memory, gates, the platform and its ways of reaching you, harnesses,
service mode and fan-out, the release flow — plus a list of the design's
strong points.

**Best for**: Understanding what lmer is and how the pieces fit before
reading any reference page.

---

### [PLATFORM-QUICKSTART.md](./PLATFORM-QUICKSTART.md)
**Platform Quickstart**

The short path to running the lmer platform (web control plane + supervising
assistant) on a host:
- Install, `setup-ui`, first run, the shared secret
- Reaching it remotely: direct bind vs an nginx reverse proxy (WebSocket
  upgrade + timeouts included)
- `LMER_PLATFORM_CONTAINER_URL` and the surviving-assistant restart gotcha
- A tour of the fleet view, spawning, answering, wind down vs exit, Ratchet
- Digest nudges: when the daemon reminds Ratchet that its spool is unread
- Ratchet's memory: the host-local store its incarnations share, what its
  file count does and does not show

**Best for**: Getting the platform running and usable in a few minutes.

Platform web guides:

- [Copy messages and code](../web/docs/CLIPBOARD.md)
- [Operator channel dock retention, operator chat count and unread indicator](../web/docs/OPERATOR-CHAT.md)
- [Fleet state in the browser tab title](../web/docs/FLEET-TITLE.md)
- [Forget all completed runs](../web/docs/FORGET-COMPLETED.md)

---

### [CONTAINER.md](./CONTAINER.md)
**Container Runtime Support**

Complete guide to using Podman with LMER. Covers:
- Container runtime selection (Podman)
- FIPS 140-2 compliance and verification
- Podman configuration (build commands, compose integration, user namespaces, SELinux)
- Container usage, volume mounts, and user ID handling
- Security settings and resource limits
- Makefile commands and troubleshooting
- Performance considerations and security benefits

**Best for**: Understanding how containers work in this project, troubleshooting container issues, and learning about FIPS compliance.

---

### [CONTAINER-LIFECYCLE.md](./CONTAINER-LIFECYCLE.md)
**Session Container Lifecycle**

How lmer runs a session container detached and follows it:
- Create, start attached, wait, record and remove
- The detach keys (Ctrl-] Ctrl-\) and the labels on every session container
- Closing the terminal no longer ends a CLI session; `lmer follow` and cleanup
- How a restarted platform finds and follows its sessions again

**Best for**: Re-attaching to a session, cleaning up stopped containers, and
understanding why sessions survive a platform restart.

---

### [PLATFORM-CONTAINER.md](./PLATFORM-CONTAINER.md)
**Platform Container Topology (`core` + OCI Overlay Addons)**

Running the orchestrator platform (control plane + UI) in the minimal `core`
container image with the `platform` and `service` OCI overlay addons via
`lmer platform --container`:
- What each artifact holds (`Containerfile` `--target core` vs `base`,
  `Containerfile.addons` `--target platform`, and `ghcr.io/lmer2/addons/service:latest`)
- The path-identity invariant (`$HOME/.lmer` mounted at the identical absolute
  path) and exactly what a renamed mount breaks
- What to mount, including the credential paths that live outside `~/.lmer`
- Why `--network=host`, the bind-address opt-in, and sessions dialing back
- Upgrades, the restart semantics of a containerized daemon, and the session
  re-attach limitation that is still open
- Spike runbook: build, run, spawn, restart, and the predictions to confirm

**Best for**: Running the platform as a pull/overlay rather than a bare-host
install + Node build, and walking the container-platform spike.

---

### [PEOPLE-AND-GRANTS.md](./PEOPLE-AND-GRANTS.md)
**Who may reach the assistant from Slack and Matrix**

The one people registry, and the grants that give each person a place and a set
of scopes:
- Adding people by Slack handle or MXID, confirmed by the transport
- Places, the project a grant reaches, scopes and presets
- How mentions are admitted and stamped, and what the host allow lists still decide
- Run limits: how many live runs a person may own per channel and in total

---

### [TIME-TRACKING.md](./TIME-TRACKING.md)
**Human time tracking**

How the platform records people's working time per project and writes each
finished entry to `timesheet.d/` in the work repo, tied to no tracker:
- The person registry (`people`, `default_person`) and how Slack, Matrix and
  web-chat identities map to a person
- Per-project settings: the stable project key, the tracking handler, client
  labels and the idle grace
- Handler definitions in `timesheet.d/.handlers/`, required fields, and the
  ledger a sync process outside lmer writes back
- The entry format and layout, hand-written entries, and the automatic and
  manual rules (idle grace, pause window, short entries)
- The timesheet writer's clone, identity, credential and change-set guard
- The settings page for people and platform-wide defaults, applied without a restart
- `/api/time/*`, `lmer-ctl time`, asking Ratchet (including setup), and the control UI

**Best for**: Turning time tracking on, defining a handler for your tracker,
and writing a sync process against the entry and ledger contract.

---

### [AUTHENTICATION.md](./AUTHENTICATION.md)
**Container Authentication and SSH Setup**

Detailed documentation on authentication mechanisms in containerized environments:
- Container-home directory structure and management
- SSH authentication methods (SSH keys, SSH agent forwarding)
- Claude API authentication and credential management
- Security considerations and best practices
- Troubleshooting authentication issues

**Best for**: Setting up SSH access for Git operations, configuring Claude API authentication, and understanding security best practices.

---

### [LOCAL-WORK-REPO.md](./LOCAL-WORK-REPO.md)
**Local work repo**

Optional: a work repo kept as a bare git repository on the platform's host, with no forge:
- `lmer work-repo init` and pointing `LMER_WORK_REPO` at it
- How the platform serves it to sessions over a unix socket, and why sessions never see its files
- What changes with no forge: run-dir citations, declared sources, tokens
- Limits, and moving to a hosted remote with a plain `git push --mirror`

**Best for**: Getting started without a GitHub or GitLab account, or understanding the trust boundary of a host-local work repo.

---

### [GATE-FASTPATH.md](./GATE-FASTPATH.md)
**Gate fast paths**

How the commit and push gates avoid re-running the test suite, and when they refuse to:
- The text-only fast path and the per-project `tests.text_diff_subset` declaration
- The test-result cache, its key, and what the key cannot see
- When the full suite always runs
- Kill switches and how to read a gate receipt's `test_scope`

**Best for**: Understanding why a gate ran a subset or skipped the suite, and declaring the subset for a new project.

---

### [GATE-CI-BASELINE.md](./GATE-CI-BASELINE.md)
**Initial baseline from CI**

How `gate-check --baseline` reuses passing CI on the exact starting commit:
- The scoped `GATE_CI_BASELINE` toggle and the work-repo `ci_baseline` coverage mapping
- Definition pins that hold each CI job to its audit, and `--print-pins` to refresh them
- The per-job decision, the bounded smoke check, and the fallbacks
- Exit codes and the `gate-baseline` receipt

**Best for**: Turning on CI baseline reuse for a project, or reading why a run did or did not use it.

---

### [CI.md](./CI.md)
**CI: runners, image builds and rehearsals**

How this repository's GitLab pipeline runs and what it needs from a runner:
- Which jobs run on the rootless runner and why `pytest` is the exception
- Image builds with buildah and digest promotion with skopeo, the `storage.conf` workaround and when it can go
- Moving a tool pin, and rehearsing the image jobs on a feature branch before a release
- Auto-cancel of superseded pipelines, and why the `pytest` entry and top-level `variables:` must not move casually

**Best for**: Changing an image job, a CI tool pin or the runner setup, or reading a cancelled or rehearsal pipeline.

---

### [LMER-CLI.md](./LMER-CLI.md)
**LMER Python CLI (lmer)**

User guide for the `lmer` command-line interface:
- Installation and global setup
- Environment variable configuration
- Task-based workflows (built-in `chat`, plus tasks loaded from the work-repo or `LMER_TASKDEF_PATHS`)
- Basic usage examples and command-line options
- Repository targeting (URLs, local paths, PR/MR/issue URLs)
- Canonical source configuration (`sources.yaml`)
- Exec mode and debugging options
- `lmer-schema validate`: checking a work repo against the schema, its output modes and exit codes
- `lmer-schema index`: previewing and backfilling the generated README index blocks (`--diff`, `--write`, exit codes), and `lmer --name` / `--goal` for recording a run's name and goal at launch
- `work sessions` and resuming a specific session by id

**Best for**: Learning how to use the `lmer` CLI tool, understanding task workflows, and getting started with LMER.

---

### [HARNESSES.md](./HARNESSES.md)
**Agent Harnesses**

How lmer abstracts the agent CLI it runs in the session container, and the
supported harnesses (Claude Code, Codex, pi):
- Selecting a harness (`--harness` / `LMER_HARNESS`)
- Capability matrix (full tier vs core tier) and per-harness env mapping
- Authentication per harness and sandbox/approval posture
- Architecture (registry, runner scripts, supervisor profiles)
- Step-by-step checklist for adding support for a new harness
- User-installed harnesses (`~/.lmer/harnesses/` drop-in, no fork required)

**Best for**: Running lmer sessions on Codex/pi, understanding what works where, and adding support for additional harnesses.

---

### [USER-HARNESS-OPENCODE.md](./USER-HARNESS-OPENCODE.md)
**Worked example: opencode as a user-installed harness**

A complete, paste-ready setup of opencode via the user-harness mechanism —
manifest, runner script, base permission config, host-side login flow, and
troubleshooting. Verified against opencode 1.18.4.

**Best for**: Setting up your first user-installed harness, or a template to
adapt for any other agent CLI.

---

### [USAGE-TRACKING.md](./USAGE-TRACKING.md)
**AI usage tracking: the per-run record and the live fleet view**

What a session spent, kept in its run directory and shown live:
- The token buckets per harness, and the deduplication rules (claude
  `message.id`, codex snapshot deltas, the pi tree)
- `ai-usage/<session-id>.yaml`: its format, who writes it and when, and what a
  killed container leaves behind
- The live view's routes, the burn ranking, limit headroom and its projection
- Per-project and per-period rollups, and the optional read-time price table

**Best for**: Reading a run's usage record, setting up prices, or interpreting
the headroom chips.

---

### [TRANSCRIPT-FORMAT.md](./TRANSCRIPT-FORMAT.md)
**The lmer transcript format (version 1)**

The public contract a drop-in harness converts its sessions into so they render
in the orchestrator's chat view:
- The three record types (`lmer.meta`, `lmer.message`, `lmer.tool_update`) with
  full field semantics and examples
- The constraints the reader enforces (append-only, self-contained lines,
  sizing, discovery, scrubbing)
- What each canonical field looks like in the chat view
- Converter lifecycle: the backgrounded tailer in `runner.sh`, per-record flush,
  and the alternative end-of-session pass

**Best for**: Making a user-installed harness's transcripts readable without
any change to lmer itself.

---

### [SESSION-ACTIVITY.md](./SESSION-ACTIVITY.md)
**Harness activity (schema 1)**

What a live session's harness is doing: working, waiting, idle or unknown:
- How each harness integration reports it, and how the supervisor normalises it
- The stale bound and the debounce that keep the indicator honest
- The activity file a drop-in harness writes, and how the UI renders the value

**Best for**: Adding activity reporting to a harness, or knowing what the chip
on the assistant's send row means.

---

### [SEND-NOW.md](./SEND-NOW.md)
**Send now: delivering a message to a busy harness**

How the operator or Ratchet gets a message into a harness mid-turn:
- `lmer-ctl send --now` and `lmer-ctl send-now`, their routes and the `steer` scope they need
- The per-harness table: claude's key, agy's submit key, why codex and pi have nothing to press
- When lmer refuses to press, the note that reports what happened, and `queued` on `/healthz`
- What the supervisor's screen model costs

**Best for**: Steering a session that is busy with a long turn, or adding a harness's send-now key.

---

### [SESSION-STATUS.md](./SESSION-STATUS.md)
**The session status document (schema 1)**

The contract a session publishes its own status-line numbers through, so the
platform can show them:
- Where the document goes (`$LMER_STATUS_DIR/status.json`) and the atomic-write
  and permission rules
- Every field, what absence means, and which parts are the harness's vocabulary
  rather than the platform's
- What the platform serves it on, and the bounds it enforces reading it
- How a drop-in harness publishes the same document

**Best for**: Showing a harness's context and usage numbers in the fleet view,
or teaching a drop-in to report them.

---

### [PROMPT-FRAGMENTS.md](./PROMPT-FRAGMENTS.md)
**Prompt Fragments**

How LMER injects session-specific markdown sections (e.g. human-user
identity) into Claude's system prompt at container start-up:
- Three-piece pipeline: Jinja2 templates under `prompts/`, the
  `render-prompt-fragment.py` renderer, and the append step in
  `claude-runner.sh`
- Template search precedence across script-relative / workspace /
  `$LMER_HOME` / `/Agents/global`
- Env-var filtering that keeps tokens (`TOKEN`/`KEY`/`SECRET`/... and URLs
  with embedded credentials) out of template context
- Step-by-step recipe for adding a new fragment (gate, template, env
  forwarding, shell block, tests, docs)

**Best for**: Understanding the `LMER_HUMAN_IDENTITY` injection machinery, or adding another prompt fragment for a future feature.

---

### [DOCUMENTATION-PROVISIONING.md](./DOCUMENTATION-PROVISIONING.md)
**Documentation Provisioning**

How lmer provides default AGENTS.md and rules/ files when the target repository doesn't have them:
- Layered override hierarchy (lmer defaults < work repo < project repo)
- Git integration via .git/info/exclude to avoid untracked file noise
- Gate-check awareness and warning behavior
- Work repo overrides for project-specific configuration
- Design rationale

**Best for**: Understanding how documentation files are provisioned, configuring per-project overrides via the work repo, and troubleshooting missing rules.

---

### [RUN-STATE.md](./RUN-STATE.md)
**Run D.M.C. — Durable Run State**

Durable per-run state in the work repo — `state.yaml`/`events.jsonl`, resume briefs, `work` CLI verbs, cleaner contract:
- The `runs/<slug>/` layout and the `state.yaml` schema — and the note that in schema form the run dir is the session dir (`_runs/<slug>/<session-id>/`, file shapes unchanged; layout per SCHEMA.md)
- Deterministic slug derivation and the completed-run policy
- `work` CLI verbs (`state`, `state set`, `event`, `resume`, `artifact`, `session-start`, `session-end`)
- Session lifecycle (seeding, owner claims, `LMER_SESSION_ID`) and fail-soft guarantees
- The generated `README.md` index block every durability push re-renders and stages with the record, the `work sessions` state words, and the launch name and goal applied once at `work session-start`
- The external cleaner contract and the deferred growth path

**Best for**: Understanding how sessions persist and resume machine-readable state, and what external tools can rely on when reading a run dir — legacy `runs/<slug>/` or a schema-form session dir.

---

### [WORK-REPO-SAFETY.md](./WORK-REPO-SAFETY.md)

Git state guards, staged-marker validation, verified publication, and recovery
for memory, work logs, and napkin repositories.

Generated index blocks: regenerated and staged before every durability
commit, and the one rebase conflict — confined to those blocks — that is
resolved by rendering again from the merged tree instead of aborting.

**Best for**: Recovering failed work publication and understanding clean retries.

---

### [SCHEMA-GUIDE.md](./SCHEMA-GUIDE.md)
**The lmer schema, for the operator**

A reading guide to SCHEMA.md, plus the two things it deliberately leaves out — how to migrate and how to check:
- What the schema is in one page: the problem, form detection, the manifest and registry, short names and the compat symlink, session dirs, the two memory scopes
- Per path: who writes it, who reads it, whether that reader dual-reads the legacy name, and the one command that exercises it
- A step-by-step migration for an existing repo, with the validator findings to expect after each step and the two areas to leave alone
- A test checklist of commands with their real output
- The generated README index blocks: who writes them, `lmer-schema index . --write` as the last adoption step and an explicit backfill at the schema-2 cut-over, and the freshness check in the test checklist

**Best for**: Planning a migration, or finding out which command would notice if you got a step wrong.

---

### [SCHEMA.md](./SCHEMA.md)
**The lmer schema (version 1)**

The normative layout of everything lmer reads and writes outside the code repos it works on — one repository holding it is a *plexus*:
- The single form: flat short-name project dirs, `_`-prefixed schema-owned names, and the `{host}/{project}/` host bucket for repos nobody has named yet
- The areas (napkin, plans, knowledge, memory at two scopes, record, `_agents/`) and their writer/shape/strictness contracts
- The `_lmer.yaml` manifest: schema int, registry identity (`repo:`/`remotes:`, repoless projects), sources, housekeeping policy
- Sessions as the unit of record (`_runs/<slug>/<session-id>[--<name>]/`), archive, and the legacy mapping
- What `lmer-schema validate` checks at each strictness tier, versioning, and the change process
- The generated `README.md` index blocks at the plexus root and in each project: the inventory rows, the `index.readme-missing` / `index.readme-stale` codes and the hand-text marker rule

**Best for**: Migrating a work repo to the schema, validating a tree with `lmer-schema validate`, and knowing exactly where a file belongs.

---

### [SCHEMA-V2.md](./SCHEMA-V2.md)
**Schema 2: one execution, one record**

What changes when the manifest declares `schema: 2`, on top of the schema-1 layout:
- Session identity and metadata: a fresh opaque UID per execution, and continuing work from a source session (`--source-session`, the unsigned-source decision)
- Repository identity, shared release claims and memory retirement
- The project index: the generated `README.md` block per project and the root project list — who writes it, the clock-free state words, the regenerate-on-conflict rule, mixed versions and the hand-text marker rule
- The compatibility rule and the schema-1 to schema-2 migration

**Best for**: Reading a schema-2 record, continuing someone else's session safely, and knowing what the generated README index block promises.

---

### [SERVICE-MODE.md](./SERVICE-MODE.md)
**Service Mode**

How `--service` and `--checkout` let lmer run against an already-running containerized project (Podman Compose stack, Podman pod, etc.) by `podman exec`-ing into the project's container instead of cloning a fresh copy. Plus **service slots**: named single-occupancy bindings from a runner to one of this host's dev services, declared in the platform's `config.json`, so several agents can share a host without two of them landing on one database.

**Best for**: Working with projects whose tests require their own runtime environment (database fixtures, Django settings, etc.), and handing out one dev stack across a fleet.

---

### [RUN-DOCUMENTS.md](./RUN-DOCUMENTS.md)
**Documents a run offers the operator**

`lmer-signal offer` / `withdraw`, the strip at the top of a run's view (and
Ratchet's chat), the viewer that renders markdown and highlights code, message
attachments drawn at their message, the routes, and the safety rules for
rendering files a worker wrote.

**Best for**: Showing a spec, plan or report to the operator for approval, and
reviewing how worker-written files are listed, served and rendered.

---

### [COMMS.md](./COMMS.md)
**The unified communications channel**

One channel per session, both directions, with the supervisor as the single
port: the agent's one command (`lmer-signal`), the message model and the bus
routes, how the platform, Slack, matrix and the terminal connect, the
first-answer-wins question flow, source tags, loop rules, and the one-release
compatibility shims.
- The message record (schema 1), its kinds and the question fold
- Supervisor routes (`/messages`) and daemon routes (`/api/comms/*`)
- Slack and matrix threads as session targets, the connectors and listeners
- Where the log lives, the drain grace, every `LMER_*` variable involved

**Best for**: Writing or operating anything that talks to a session, and
understanding what `lmer-signal` does with what you post.

---

### [MATRIX-CHAT.md](./MATRIX-CHAT.md)
**Matrix Chat Bridge**

`lmer-matrix-bridge`: one platform daemon in a Matrix room, so a run that needs
a human can be answered from a phone.
- What the room shows: a thread per run, transitions only, and why the two
  question states read differently (one continues a session, one starts a
  container)
- Setup: the `matrix` extra, the `matrix` section in `config.json`, the three
  `LMER_MATRIX_*` secrets, `register` and `check`
- The allowlist: explicit MXIDs only, humans and bots alike, and why this
  deliberately does not match domains the way `LMER_PUSH_ALLOW_LIST` does
- Encryption: the crypto store, the recovery key, and the one state where the
  bridge refuses to start rather than mint a fresh device
- Attachments: the three preconditions, and what happens when one fails

**Best for**: Setting up the Matrix bridge, deciding who may answer what, and
diagnosing a room that has gone quiet.

---

### [PRESETS.md](./PRESETS.md)
**Startup Presets**

Named, operator-defined startup configurations (`LMER_PRESETS_FILE`) that a session starter selects by name — via a `$preset:<name>` Slack token or `lmer --preset` / `LMER_<TASK>_PRESET` / `LMER_PRESET` on the CLI:
- The presets file: JSON format, field reference (`checkout`, `service`, `env`, `args`)
- Loading and validation rules (forgiving by design) and the trust model
- Per-consumer merge semantics (Slack listener vs. direct CLI) and why they differ
- Contributor checklist for adding a preset field, and troubleshooting

**Best for**: Defining reusable startup configurations (e.g. service-mode stacks), and understanding exactly how a preset combines with an explicit invocation.

---

### [MCP-CONFIGURATION.md](./MCP-CONFIGURATION.md)
**MCP Server Configuration**

How `.mcp.json` is loaded and how MCP servers are exposed to Claude inside the lmer container. lmer wires none by default; browser automation is the `chrome-agent` skill rather than an MCP.

**Best for**: Adding or troubleshooting Model Context Protocol servers, and deciding whether a capability wants an MCP or a CLI.

---

### [gitlab-pipeline.md](./gitlab-pipeline.md)
**GitLab Pipeline Monitor**

Reference for the `gitlab-pipeline` helper that watches and traces GitLab CI/CD pipelines from inside (or outside) the lmer container.

**Best for**: Debugging failing CI jobs and tailing pipeline output.

---

### [DEVELOPMENT.md](./DEVELOPMENT.md)
**Development Conventions**

Design decisions and code conventions for working on lmer itself, recorded as dated sections with rationale (e.g. stdlib dataclasses vs. pydantic for internal records).

**Best for**: Contributing to lmer's own source and understanding why the code is shaped the way it is.

---

### [RELEASE-FLOW.md](./RELEASE-FLOW.md)
**Release Flow — GitLab-Driven, Read-Only GitHub**

Canonical explanation of how a public release ships, as a tracked lmer run with durable state and receipts:
- Topology: canonical GitLab instance, GitHub as a read-only mirror/publish target, tokenless PyPI upload via trusted publishing (OIDC)
- The two-leg release run (Leg 1 prep, human release-MR merge gate, Leg 2 ship) and the push ordering (GitHub green before any GitLab publish)
- Watch/resume semantics, single-flight locking, and per-step idempotency keyed on the recorded merge SHA
- The signing model (SSH-signed `v*` tags — signed for history, **not verified by CI**) and where authorization actually sits: the mirror's `v*` tag ruleset, the `pypi` environment's tag-pattern policy, and its required reviewer — plus an honest residual-risk statement
- Version reuse (no `skip-existing`; PyPI's own refusal is the gate), the "Re-run failed jobs" recovery ladder, error paths, and the deferred first production release with its prerequisites

**Best for**: Understanding the release flow end-to-end, cutting a release, and evaluating the publish-authorization threat model.

---

### [RELEASE-GUARD.md](./RELEASE-GUARD.md)
**Release Guard — Leak Scan and Pre-Push Guard**

Reference for `lmer-release-guard`, the tool the release run uses before anything reaches the public mirror:
- `scan` / `scan-text`: what is scanned, the generic detectors, masking, exit codes
- `prepush`: the ref allow list, the ancestry denylist, guard strings and live secrets
- The project tier's `release.leak_scan` block and its validation (`check-config`)

**Best for**: Onboarding a project's leak-scan configuration and reading a release run's `leak-scan.md`.

---

### [RELEASE-ADOPTION.md](./RELEASE-ADOPTION.md)
**Release Flow — Per-Repo Adoption Checklist & Runbooks**

How a repository adopts the release flow (configuration plus prerequisites, never design changes):
- The parameter surface (GitHub target URL, tag prefix, signing-key reference, changelog mechanism, the `leak_scan` block, optional dependency refresh)
- Prerequisite checklists: GitHub mirror controls, PyPI trusted publisher, GitLab protected tags, credentials
- Rotation runbook for the fine-grained PAT and the release SSH signing key
- Burned-version and GitHub `main` divergence remediation runbooks
- The bootstrap sequence (lmer first, then ctl)

**Best for**: Operators onboarding a new repository onto the release flow and running the credential-rotation or repair runbooks.

---

### [RELEASE-PROD-SETUP.md](./RELEASE-PROD-SETUP.md)
**Production Release Setup — Operator Receipts**

One-time, operator-performed production configuration receipts for the lmer release flow — each item ticked with date and actor (never a secret value):
- Signing keypair, mirror branch protection, and the authorization controls that gate a release: the `v*` tag ruleset, the `pypi` environment tag-pattern policy, and its required reviewer
- Production PAT issuance and provisioning, bot account signing key, PyPI trusted publisher, GitLab protected tags
- Mirror PR/collaborator policy
- Split into **gating** receipts and **hardening** items: a release run must refuse leg 2 while any gating item is unchecked; hardening is tracked separately so it neither blocks a release nor passes unnoticed

**Best for**: The operator completing (and auditors reviewing) the production setup checklist before the first release run.

---

## Quick Navigation

- **New to LMER?** Read [HOW-LMER-WORKS.md](./HOW-LMER-WORKS.md) for the picture, then [LMER-CLI.md](./LMER-CLI.md) to learn how to use the tool
- **Setting up containers?** See [CONTAINER.md](./CONTAINER.md) for Podman configuration
- **Having auth issues?** Check [AUTHENTICATION.md](./AUTHENTICATION.md) for SSH and API setup
- **Cutting a release?** Start with [RELEASE-FLOW.md](./RELEASE-FLOW.md) for the release flow, then [RELEASE-ADOPTION.md](./RELEASE-ADOPTION.md) and [RELEASE-PROD-SETUP.md](./RELEASE-PROD-SETUP.md) for adoption and operator setup
- **Talking to a session from Slack, matrix or the chat pane?** See [COMMS.md](./COMMS.md)
- **Announcing runs that want a human into a Matrix room?** See [MATRIX-CHAT.md](./MATRIX-CHAT.md)
- **Tracking people's time per project?** See [TIME-TRACKING.md](./TIME-TRACKING.md)
- **Deciding who may talk to the assistant, and what they may ask?** See [PEOPLE-AND-GRANTS.md](./PEOPLE-AND-GRANTS.md)
- **Migrating a work repo to the schema?** Start with [SCHEMA-GUIDE.md](./SCHEMA-GUIDE.md) for the plan and the checks, and read [SCHEMA.md](./SCHEMA.md) for the normative layout
- **Need to troubleshoot?** All documents include troubleshooting sections

---

## Additional Resources

- **Container Image**: `lmer` (Oracle Linux 9 Slim FIPS)
- **Repository**: See `README.md` in the project root for general project information
- **Task Definitions**: See [TASKDEFS.md](./TASKDEFS.md) for the format and authoring guide. `taskdef/` in the repo root holds the built-in task types (currently `chat`). Additional tasks can be loaded by pointing `LMER_TASKDEF_PATHS` at directories containing more taskdefs.
