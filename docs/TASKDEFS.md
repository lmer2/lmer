# Task Definitions

A *taskdef* is the prompt and supporting context that defines a task type
(the built-in `chat`, `orchestrate` and `release`, plus any custom tasks you
supply). It is rendered into the Claude Code
session when the user runs `/start` (and `/followup`, if the taskdef provides
one).

## Anatomy

A taskdef is a directory containing `instructions.txt` and, optionally,
`followup.txt` and a per-task `task.yaml` manifest:

```
taskdef/
└── my-task/
    ├── instructions.txt   # rendered by /start
    ├── followup.txt       # rendered by /followup (optional)
    └── task.yaml          # per-task manifest (optional)
```

Tasks are discovered from multiple sources, in this precedence order
(first match wins):

1. **Work-repo project-scoped** — `{work_repo}/{host}/{project}/taskdef/`,
   applies only when working on that project.
2. **Work-repo global** — `{work_repo}/taskdef/`, applies to every project.
3. **`LMER_TASKDEF_PATHS`** — colon-separated list of extra directories
   passed via the environment.
4. **`/taskdef`** — the dedicated taskdef content repo clone, when
   configured. The **canonical source** of the clone's URL and ref is the
   work repo's `sources.yaml` declaration (`sources.taskdef.repo` /
   `ref`) when present; `LMER_TASKDEF_REPO` / `LMER_TASKDEF_REF` act as
   mismatch-checked overrides of that declaration — when both are set and
   disagree, the session stops and asks rather than silently picking one
   (headless sessions refuse to start). With no declaration and no env
   var, behavior is unchanged legacy: nothing is cloned and this tier is
   simply absent. `/taskdef` is appended after any user-supplied
   `LMER_TASKDEF_PATHS` entries; the resolved ref pins the clone to a
   branch/tag/SHA (the rollback lever). For the `sources.yaml` schema,
   resolution table, and trust rule, see the sources.yaml section in
   [LMER-CLI.md](./LMER-CLI.md).
5. **Built-in** — the `taskdef/` directory shipped with this repository.

This lets a project ship a customised taskdef in its work-repo project
directory that shadows the built-in one (or adds a new task type) without
touching the agents/global repo.

When a taskdef repo *is* configured (declared in `sources.yaml` or via the
env var) and a higher-precedence tier — work-repo project, work-repo
global, or an `LMER_TASKDEF_PATHS` entry — shadows one of its taskdef
names, `/start` prints a loud per-name warning naming the winning tier.
Shadowing stays a supported override feature (see below); the warning
makes it deliberate rather than accidental.

## The per-task manifest (`task.yaml`)

A taskdef whose instructions require the **masterplan plugin** declares that
need in a `task.yaml` beside its `instructions.txt`:

```yaml
masterplan: true
```

At session start the container provisioning gate
(`lmer_cli.container.masterplan`, called from `libexec/claude-runner.sh`)
resolves the active task's `task.yaml` through the same tier precedence as
every other taskdef file and, when the flag is truthy (`true`/`1`/`yes`),
installs the masterplan plugin and exports `MASTERPLAN_RUNS_DIR` — exactly as
if `LMER_MASTERPLAN=1` had been set. Without the declaration, a custom
taskdef that tells the agent to run `/masterplan` comes up without the plugin
unless the operator remembers the env toggle at launch.

Notes:

- Like `instructions.txt`/`followup.txt`, the manifest resolves per-file:
  the highest-precedence tier shipping a `task.yaml` wins, so a work-repo
  override can flip the flag either way.
- An unreadable, malformed, or non-mapping manifest counts as "not
  declared" — provisioning is logged-never-fatal and a bad YAML file must
  not flip masterplan on (or take the session down).
- The dedicated `masterplan` taskdef needs no manifest (`LMER_TASK=masterplan`
  implies the workflow), and a truthy `LMER_MASTERPLAN` still enables it for
  any task. An explicit `LMER_MASTERPLAN=0` switches off the env toggle only;
  it does not veto a taskdef declaration.
- Distinct from the source-root `taskdef.yaml` (schema versioning, below):
  `task.yaml` sits inside one task's directory and describes that task.

### `push_allow:` — taskdef-declared push targets

A taskdef that knows where its sessions must push can declare it, so the
operator does not have to configure `LMER_PUSH_ALLOW_LIST` for a target the
task requires by definition:

```yaml
push_allow:
  - gitlab.example.com/group/project
  - github.com/group/mirror|refs/tags/*
```

The entries use exactly the `LMER_PUSH_ALLOW_LIST` grammar (see
[LMER-CLI.md](./LMER-CLI.md) and the `lmer_cli.push_allow` module docstring),
and the two sources are **unioned** — any single entry granting the target
allows the push. A bare entry still authorizes branch refs only.

**This key does NOT follow normal tier precedence.** It resolves from the
**trusted tiers only** — the `LMER_TASKDEF_PATHS` directories, then the
shipped taskdef root. The work-repo tiers
(`{work_repo}/{host}/{project}/taskdef/` and `{work_repo}/taskdef/`) are
excluded, and so are the pre-resolved `LMER_TASKDEF_DIR` /
`LMER_TASK_INSTRUCTIONS` fallbacks, which may point into one. The reason is
the threat model, not tidiness: every agent session pushes to the work repo
through routine `work commit`, so a `task.yaml` landed there would let one
session grant push targets to every later session of that task type,
org-wide, without ever passing review. Those tiers keep their normal
first-match precedence for benign keys like `masterplan:` — the exclusion is
specific to `push_allow`.

Resolution is fail-soft in the same way as `masterplan:`: a missing,
unreadable, malformed or wrongly-typed manifest contributes **no entries**
and never breaks the gate. Only a top-level list of **strings** counts;
anything else (a mapping, a nested list) is ignored rather than stringified
into a junk entry.

> **The name is reserved for the grant.** `taskdef/release/task.yaml`
> records the *roles* a release session must be able to push to
> (`target: github_mirror`, whose concrete repositories are per-adopter
> parameters) — that block is documentation-only, nothing parses it, and it
> is called **`needs.push_targets`**, not `push_allow`. The distinct name is
> the point: a documentation block sharing the grant's name would be one
> stray dedent — a diff that reads as whitespace, in a file whose reviewers
> have no reason to read it as a permission change — away from becoming a
> live push grant. Only the **top-level** `push_allow` key grants, and only
> a list of strings there counts.

### `push_delivery:` — whether the task's deliverable is a push

```yaml
push_delivery: true
```

The spawn-time push allow-list check (#196, see `LMER_PUSH_ALLOW_WARNING` in
[LMER-CLI.md](./LMER-CLI.md)) **refuses** a launch whose target repository no
allow-list entry names only when the task delivers by pushing; every other
task gets a warning and starts. A taskdef says which it is with a top-level
boolean `push_delivery`. Without one, lmer falls back to its canonical
push-delivering names (`develop`, `followup`, `masterplan`, `modernize`,
`release`), so a taskdef under any other name — an adopter's `implement` or
`fix` — should declare `push_delivery: true`, and a read-only task that
happens to carry one of those names declares `push_delivery: false`.

It resolves exactly like `push_allow:` — **trusted tiers only**, fail-soft,
and only a real YAML boolean counts (`"yes"` or `1` is ignored and the name
fallback applies). The declaration changes only what happens at launch:
`gate-push` enforces the allow list for every task whatever it says.

## Tier ownership

Each tier has one clear owner:

- **Built-in (`taskdef/` in this repo)** — the base taskdef templates and
  shared partials: `base-task.jinja2` (the shared document skeleton), the
  cross-cutting partials (`run-state.jinja2`, `service-mode.jinja2`,
  `changelog.jinja2`, `provider-tooling.jinja2`, `phasic.jinja2`,
  `self-dev.jinja2`), the `chat` taskdef as the zero-config fallback,
  `orchestrate` (the platform's Ratchet), and `release`.
  Everything here is generic. Changing a template here means a release of
  this repo.
- **The dedicated taskdef content repo (`LMER_TASKDEF_REPO`)** — the real
  task bodies (`develop`, `followup`, `review`, `modernize`, `masterplan`):
  schema-2 `{% raw %}{% extends 'base-task.jinja2' %}{% endraw %}` bodies
  that override named blocks and contain only what makes each task itself.
  Prompt iteration is a push to that repo — no image rebuild. The content
  repo's CI proves its bodies render against a pinned base via the render
  matrix's external-source mode: from a checkout of this repo at the pinned
  tag, `LMER_RENDER_SOURCE=<clone of the content repo> uv run pytest
  tests/test_taskdef_render_matrix.py -q` renders every taskdef directory
  under the given path — honoring its root `taskdef.yaml` — against that
  checkout's built-in base.
- **Work repo** — override tiers. The project tier customises one project;
  the global tier customises every project. **Work-repo-only mode is
  first-class**: with no dedicated taskdef or napkin repo configured, the
  work repo alone serves both (taskdefs from `{work_repo}/taskdef/`
  extending the built-in base across tiers, napkin at `{work_repo}/napkin/`
  captured by `work commit`). One work repo, nothing else.

## The base template

`taskdef/base-task.jinja2` defines the shared spine of every task document
as ordered, individually overridable Jinja blocks: `intro` → `service_mode`
→ `run_state` → `branch_setup` → `self_dev` → `phase0_tools` (containing
`provider_tooling`) → `project_info` → `secrets` → `clean_gate` →
`task_phases` → `changelog` → `phasic` → `delivery` → `close_out` →
`do_not` (containing `do_not_branch_rule` and `do_not_extra`).

A schema-2 body extends the base and overrides only what makes it that
task. `intro` and `task_phases` are the required per-task pieces —
`task_phases` is the task's own workflow and renders empty if not
overridden. Add task-specific HARD RULES via `do_not_extra` instead of
replacing the whole `do_not` list; a task that continues on an existing
branch instead of creating one (e.g. `followup`) overrides just the
branch-discipline rule via `do_not_branch_rule`; extend a block while
keeping its base content with `{% raw %}{{ super() }}{% endraw %}`.

The inherited `do_not` block also forbids worklogs, progress notes, and task
journals in the target repository. Task progress belongs in the work
repository's run directory through `work log` and `work artifact`; task-specific
templates should reinforce that destination rather than introduce a repository
journal of their own.

## Schema versioning

A taskdef *source root* (any directory on the precedence list) declares its
schema in a `taskdef.yaml` manifest:

```yaml
schema: 2
```

- **Schema 1 (legacy)** — include-style bodies, rendered exactly as before
  manifests existed. **An absent manifest means schema 1** — this
  grandfather clause keeps existing work-repo and `LMER_TASKDEF_PATHS`
  collections working unchanged.
- **Schema 2** — bodies may extend `base-task.jinja2` and override its
  blocks; the block lint (below) applies.

The renderer declares the schemas it supports and checks the manifest of
**every source root the render actually consults**: the root the rendered
file resolved from, and the root of each parent template it (transitively)
extends — the same roots the source banner reports, so a tier that shadows
`base-task.jinja2` under an unsupported schema is gated too. A manifest in
an unused tier is never consulted, so a stale manifest in an inactive tier
cannot break sessions. An unsupported schema in any consulted root fails
`/start` loudly, naming the source, its schema, and the supported set. Cross-source skew is
what schema versioning guards; *within* schema 2, base evolution is guarded
by the block-interface stability policy below.

## Shadowing and source banners

Because all tiers share one loader search path, **template shadowing across
tiers is a supported override feature**: a work-repo tier can shadow not
just whole taskdefs but also `base-task.jinja2` or any shared partial (e.g.
patching one shared block for a single deployment) — no loader
configuration needed.

To keep shadowing observable, `/start` prints a greppable banner naming the
resolved source of the rendered template and of every parent template it
extends:

```
taskdef source: /taskdef (schema 2)
taskdef source (base-task.jinja2): /Agents/global/taskdef (schema 1)
```

`/followup` prints the same for `followup.txt`, which resolves
independently through `find_taskdef_file` — a taskdef's `instructions.txt`
and `followup.txt` can straddle tiers.

## Block-interface stability policy

Jinja **silently ignores** a child block whose name no longer exists in the
parent — renaming or removing a base block would silently drop content from
every extending body while everything still renders green. Two guards:

1. **Renaming or removing a block in `base-task.jinja2` is a schema bump.**
   Treat the block set as a public interface.
2. **The renderer lints blocks at render time**: every top-level override
   block a child defines must exist somewhere in its parent chain, or
   `/start` fails loudly. The lint walks the template AST (`env.parse` →
   `Extends`/`Block` nodes), so a *new* block nested inside an overridden
   block — legal Jinja — is not flagged.

## Template format

`instructions.txt` and `followup.txt` are Jinja2 templates. When `/start`
fires, the template is rendered with:

- every `LMER_*` environment variable (e.g. `{{ LMER_REPO_URL }}`,
  `{{ LMER_TASK }}`, `{{ LMER_TASK_TARGET }}` — empty for a local filesystem
  path target such as `lmer chat .`) — minus sensitive entries:
  a name matching `TOKEN | KEY | SECRET | PASSWORD | CREDENTIALS`
  (case-insensitive) is dropped from the context entirely, and a value that
  is a URL with embedded credentials is redacted in place to its tokenless
  form, so `{{ LMER_REPO_URL }}` renders `https://host/path` even when the
  session's variable carries `oauth2:<token>@` and `{% if LMER_REPO_URL %}`
  guards keep firing. The redact-in-place half deliberately differs from the
  prompt-fragment renderer, which *drops* credentialed URLs outright (see
  [PROMPT-FRAGMENTS.md](./PROMPT-FRAGMENTS.md)): taskdefs legitimately print
  the repo URL, fragments never need it. The taskdef renderer takes both
  rules from `work_repo.utils` (`is_secret_env_name`,
  `strip_url_credentials`); the fragment renderer carries its own copy of
  the same name pattern because it must stay dependency-free (it runs from
  whatever install location the runner scripts find it at). The taskdef
  value filter is layered: the URL strip is userinfo-scoped (only the
  `user:password@` segment is removed; query strings and fragments
  survive), then `work_repo.utils.redact_secrets` runs as a shape-only
  backstop over each value, stamping `***REDACTED***` over known token
  prefixes and URL userinfo embedded inside larger values — the shapes a
  structured value like an `LMER_SPAWN_AGENTS_CONFIG` overlay can carry.
  The backstop deliberately skips `redact_secrets`' env-value sweep
  (`secret_values=[]`): a secret-named variable can hold non-secret text —
  `LMER_GITLAB_TOKEN_HOST` is a hostname — which the sweep would stamp out
  of every URL containing it. The cost is the boundary: a secret whose
  shape is not a known token prefix (and is not URL userinfo) is not
  detected. The fragment renderer has no backstop; its filter is the
  userinfo-scoped drop rule alone.
- `{{ work_mode }}` — `finish` (default) or `phasic`
- `{{ instructions_file }}` — the absolute path of the file being rendered
- `{{ taskdef_name }}` — the directory name of the active taskdef
- `{{ taskdef_file }}` — alias for the path of the rendered file
- `{{ is_github }}` / `{{ is_gitlab }}` — booleans for the main task
  target's provider, so a template can branch on the review interface (e.g.
  use `github-review` vs `gitlab-review`). The host is taken from
  `LMER_REPO_HOST` (falling back to the host parsed from `LMER_TASK_TARGET` —
  empty for a local filesystem path target — then `LMER_REPO_URL`);
  github.com and GitHub Enterprise hosts set `is_github`,
  any other non-empty host sets `is_gitlab`, and both are `False` when no host
  can be determined.
- `{{ available_taskdefs }}` — the taskdefs a run can draw on, as a list of
  `{name, purpose, path}` mappings. It holds the built-in purpose table's
  names first (develop, review, spec, masterplan, modernize, followup,
  release, chat, orchestrate), then every other directory carrying an
  `instructions.txt` in the start hook's search tiers, sorted by name.
  `path` is the `instructions.txt` that wins the same first-match walk
  `/start` uses to resolve a taskdef. It is `None` for a built-in name that
  no tier carries, so a template can say the file is missing instead of
  pointing at it. A name outside the purpose table gets a generic purpose.
  `chat` renders this list in its "Pivoting to development work" section,
  so a chat run knows which taskdef to read when the conversation turns
  into develop or review work.

To emit a literal `{{ VAR }}` in the rendered output (e.g. when documenting
the template format itself), wrap it in a Jinja string: `{{ '{{ VAR }}' }}`.
For longer literal blocks, use `{% raw %}...{% endraw %}`.

## Shared partials

Templates can pull in shared snippets with Jinja's `include` directive. The
included file is resolved against the taskdef's parent directory first, then
against the work-repo taskdef directories (project-scoped, then global), then
against every entry on `LMER_TASKDEF_PATHS`, then against the built-in taskdef
root.

The built-in `taskdef/service-mode.jinja2` is a good example: it expands to
service-mode-specific guidance only when `LMER_SERVICE_MODE=1`, and several
taskdefs include it.

```jinja2
{% raw %}{% include 'service-mode.jinja2' %}{% endraw %}
```

`thread-updates.jinja2` supplies the common human-facing posting policy for
chat, develop, and review: acknowledge substantive work, then post at actual
phase changes, for decisions, and for results. Diagnostics stay in the run
record. Connector receipt reactions and quiet keepalive notes are documented
in [COMMS.md](COMMS.md).

Chat includes the partial from this repository. The develop/review taskdefs
in the work repository include the same partial with `ignore missing` so an
older runtime can still render them. Deploy the runtime containing the
partial and quiet-note handling before relying on the updated work-repo
taskdefs; both changes are needed for the shared policy to take effect.

## Patterns

When writing a new taskdef, the templates shipped under `taskdef/` and any
external taskdef collections on `LMER_TASKDEF_PATHS` are worth reading as
references. The recurring patterns:

1. **Open with context.** State what the user wants, where the file lives,
   and what work mode is active — this orients the session immediately.
2. **Include shared partials** for cross-cutting concerns (service mode,
   changelog rules, secret-handling reminders).
3. **Make the `work` integration explicit.** Tell the session when to call
   `work read-project-info`, when to `work log`, and when to `work commit`.
4. **Structure non-trivial tasks as phases** (e.g. Phase 0: tools,
   Phase 1: explore, Phase 2: interview, Phase 3: implement). This pairs
   well with `/start phasic`.
5. **End with HARD RULES** for things that must not happen (no commits
   without approval, no pushing without permission, etc.).

## Adding a taskdef

1. Create the directory: `mkdir -p ~/my-tasks/my-task`
2. Write `instructions.txt` (and `followup.txt` if `/followup` makes sense).
3. Add the parent directory to `LMER_TASKDEF_PATHS`:
   `export LMER_TASKDEF_PATHS=~/my-tasks`
4. Launch with `lmer my-task <repo>` and run `/start` inside the session.

A minimal `instructions.txt`:

```jinja2
{% raw %}You are chatting with the user about {{ LMER_REPO_URL }}.

The current work mode is `{{ work_mode }}`.{% endraw %}
```
