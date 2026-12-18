## LMER Python CLI (lmer)

Python-first CLI for running LMER with a repository target, cloning inside the container, and optional persistent workspaces.

The unified entry point organizes all operator and agent tools under `lmer <group> <verb>`: `lmer run <task> [target...]` (with `lmer <task> [target...]` preserved as a compatibility shorthand), `lmer gate check|commit|push|checkpoint|release-guard`, `lmer work`, `lmer schema`, `lmer gitlab review|pipeline`, `lmer github review`, `lmer doctor`, `lmer reset`, `lmer signal`, `lmer ask`, `lmer session`, `lmer target`, `lmer chrome`, `lmer slack`, and `lmer matrix`.

Legacy `bin/*` and standalone console scripts remain available as quiet shims during the migration window.

## Table of Contents

- [Prerequisites](#prerequisites)
- [Installation](#installation)
- [Environment Variables](#environment-variables)
- [Canonical Source Declarations (`sources.yaml`)](#canonical-source-declarations-sourcesyaml)
- [Work-Repo Claude Assets](#work-repo-claude-assets)
- [Tasks](#tasks)
- [Basic Usage](#basic-usage)
  - [Starting Your Task](#starting-your-task)
- [Local work repo (`lmer work-repo init`)](#local-work-repo-lmer-work-repo-init)
- [Building the Container Image](#building-the-container-image)
- [Command-Line Options](#command-line-options)
  - [Startup presets (`--preset` / `LMER_<TASK>_PRESET` / `LMER_PRESET`)](#startup-presets---preset--lmer_preset)
- [Validating a plexus (`lmer-schema validate`)](#validating-a-plexus-lmer-schema-validate)
- [Sessions and resume (`work sessions`)](#sessions-and-resume-work-sessions)
- [Troubleshooting](#troubleshooting)

### Prerequisites
- Podman installed
- Container image built or pulled:
```bash
make build
```

### Installation

#### uv tool install (recommended)

Releases are published to [PyPI](https://pypi.org/project/lmer/). The GitHub
mirror's `main` branch carries the same released code:

```bash
# Latest release (recommended)
uv tool install lmer

# The same, from the mirror's main branch
uv tool install lmer --from git+https://github.com/lmer2/lmer@main
```

The platform's web UI is built from source, so the platform needs a checkout;
see [PLATFORM-QUICKSTART.md](PLATFORM-QUICKSTART.md).

This installs the `lmer` command globally via uv's tool management. The container image has all rules, task definitions, and hooks baked in — no local checkout needed.

To upgrade later:
```bash
uv tool upgrade lmer
```

**Authentication setup**:

Most users authenticate Claude with their Claude.ai subscription. Run `/login` inside a `claude` session on your host once — this creates `~/.claude/.credentials.json`, which `lmer` automatically mounts into the container. No API key required.

If you authenticate via API key instead, place it in `~/.lmer/.env`:
```bash
mkdir -p ~/.lmer
cat > ~/.lmer/.env <<'EOF'
ANTHROPIC_API_KEY=your-anthropic-api-key
GITLAB_TOKEN=your-token-here
EOF
```

For full details on Claude and Git authentication, see [AUTHENTICATION.md](AUTHENTICATION.md).

#### Developer mode

For developing lmer itself, clone the repo and install in editable mode:

```bash
git clone https://github.com/lmer2/lmer.git ~/Agents/global
cd ~/Agents/global
uv tool install -e lmer --from .
```

In developer mode, the local Containerfile is used for builds, and local directories are mounted into the container so changes take effect immediately.

### Environment Variables

LMER automatically loads environment variables from `.env` files and passes them to containers. It checks the following locations (later entries take priority):

1. Repository root `.env` (developer mode only)
2. `~/.lmer/.env` (both modes)
3. Current working directory `.env`

All variables from `.env` files are automatically merged into the container environment. Variables already set in the environment take precedence over `.env` values.

Outside containers (unless `LMER_ENV_ISOLATED=1`), `lmer gate push` (and `.git/hooks/pre-push`) as well as `lmer gitlab` (`review`, `pipeline`, and the `gitlab-review` / `gitlab-pipeline` scripts) and `lmer github` (`github-review`) also read only their own scoped keys (`LMER_PUSH_ALLOW_LIST` for the push gate; `GITLAB_*`, `GITHUB_*`, `GH_TOKEN*` for the forge CLIs) from `~/.lmer/.env` without modifying process-global `os.environ`. The forge fallback is switched on at those commands' entry points only: other code that shares the token helpers, such as the platform daemon's MR-activity poller and the CI baseline, reads the exported environment alone. `LMER_*` keys such as `LMER_GITLAB_TOKEN_HOST` or `LMER_WORK_REPO` are not taken from the file by the forge CLIs, so a generic `GITLAB_TOKEN` kept only in `~/.lmer/.env` needs `LMER_GITLAB_TOKEN_HOST` exported (or use `GITLAB_TOKEN_<host>`). Inside containers, `~/.lmer/.env` is never consulted for push grants.

Example `.env` file:
```bash
GITLAB_TOKEN=your-token-here
GITLAB_HOST=gitlab.com
ANTHROPIC_API_KEY=your-anthropic-api-key
GH_TOKEN=your-github-token
```

#### LMER-Specific Environment Variables

- **`LMER_CODEX_CONFIG_SEED`** - Optional host-readable TOML seed in the platform daemon's environment. Copied only into new run-scoped Codex homes; existing preferences win. An unreadable seed refuses only a codex launch: the daemon refuses a request that names codex, and otherwise the session's `lmer` refuses if the harness it resolves is codex (see `LMER_CODEX_CONFIG_SEED_ERROR`). Other launches log a warning and start without it. Host-only, not forwarded to containers. See [CODEX-CONFIG.md](./CODEX-CONFIG.md) for durable locations, scope, and upgrade behavior.
- **`LMER_CODEX_CONFIG_SEED_ERROR`** - Set by the platform daemon on every `lmer` it spawns: why `LMER_CODEX_CONFIG_SEED` could not be read, or blank when it could. `lmer` refuses (exit 2) when it is non-blank and the harness it resolved is codex, and drops it either way, so it never reaches the container. Not an operator setting.

The following environment variables control LMER behavior:

- **`LMER_RESOURCES_DIR`** - Optional path to a directory laid out like the lmer repository (`AGENTS.md`, `rules/`, `taskdef/`, `hooks/`, `agent-files/`, …). When set, it overrides where lmer reads its bundled resources, ahead of every other location, in every reader: `lmer_cli.resources.resources_root()` (which takes it as given), and the built-in taskdef lookup, the `rgr` / docs hooks and the `bin/*` shims' `PYTHONPATH` fallback (which use it only when the path exists). Unset or empty, each reader keeps its own defaults: `resources_root()` tries a development checkout, the installed wheel, then `/Agents/global`; the in-container lookups try `/home/developer/.lmer`, `/Agents/global`, then the checkout they ship in. Mainly for tests and for running an unpacked copy of the resources; not forwarded into the container.

- **`LMER_WORK_REPO`** - **Required.** The work repo where lmer persists worklogs, gate-check results, and per-project notes across sessions. Usually a remote URL (SSH or HTTPS) the container can clone, pull from, and push to. Optionally, for setups without a hosted remote, a **local work repo**: a bare repository on this host, given as an absolute path, `~/...` or `file:///...` and created with [`lmer work-repo init`](#local-work-repo-lmer-work-repo-init). The platform owns a local work repo and serves it to sessions over a unix socket. A session gets only that socket, mounted read-only at `/lmer-work-git`, and receives `LMER_WORK_REPO=ext::python3 /Agents/global/libexec/lmer-work-git %S`. A launch with a local work repo is refused (exit 2) when the path does not exist or is not a bare repository, when `lmer platform run` is not serving it, or when the platform serves a different repo; nothing is created. A relative path is refused. A hosted URL is unaffected by all of this. See [LOCAL-WORK-REPO.md](./LOCAL-WORK-REPO.md).

- **`LMER_WORK_REPO_TOKEN`** - Provider-agnostic token used to authenticate against the work repo. Highest-priority lookup for work-repo clones, so it isolates the work-repo credential from per-host target-repo tokens. Works for GitLab, GitHub, and self-hosted hosts. When set, lmer resolves an `LMER_WORK_REPO=git@host:…` URL to HTTPS authentication; immediately before the container clone, the token moves into a mode-`0600` session credential file and Git receives only the clean HTTPS URL. The legacy `GITLAB_TOKEN_worklog` is still honored as a fallback for existing setups.

- **`LMER_WORK_REPO_PATH`** - In-container clone location of the work repo. Defaults to `/work`; rarely needs overriding.

- **`LMER_WORK_REPO_REF`** - Optional **branch name** on the work repo to check this session's `/work` clone out at, before the manifest is read. Lets a change to the work repo's manifest or layout be live-tested from a branch: the session is set up from that branch's tree, and `work commit` publishes to the branch's upstream (it never touches the default branch). Applies to an existing clone as well as a fresh one, so a re-entered service-mode container is switched too; an existing local branch of that name is fast-forwarded to the fetched tip (a diverged branch is refused, never reset) and its upstream is repointed to the branch if it pointed elsewhere. **While the session runs on the branch, its records are visible only on that branch:** the platform's work-repo mirror fetches the default branch only, so the run list, answer cards and resume briefs do not see them until the branch is merged. A launch that needs to be answered or resumed through the platform should not use this variable. Branch-only by design — a tag or commit SHA would leave a detached HEAD with no upstream for `work commit` to publish to, so a ref that is not a branch on the work repo is refused at startup with a clear error (exit 2) instead of failing at the first write. Forwarded into the container; unset means the work repo's default branch, as before.

- **`LMER_WORK_REPO_CREDENTIAL_FILE`** - **Computed and injected inside the container** (not a host input): the mode-`0600` session credential file created for the work-repo clone. `lmer doctor` uses a disposable copy for same-host declared-source probes, so Git cannot alter the live credential on success or authentication failure. The entrypoint discards any inherited value before minting this path; setting it on the host or in `.env` has no effect.

- **`LMER_NAPKIN_REPO`** - Optional Git URL (SSH or HTTPS) of a dedicated *napkin* repo for shared team working notes. When set, lmer clones it to `/napkin` inside the container and points `LMER_NAPKIN_PATH` there. When unset, napkin falls back to the work repo's `sources.napkin` declaration in `_lmer.yaml sources:` or the legacy `sources.yaml` if one exists (see [Canonical Source Declarations](#canonical-source-declarations-sourcesyaml)), else to a `napkin/` subdir of the work repo. This variable is an explicit, **mismatch-checked override** of the declaration, not the only way to point at a napkin source: when a declaration also exists and the two URLs are equal after normalization, the env value wins silently (it supplies the credential the declared form lacks); when they differ, lmer stops and asks interactively which to use, or exits 2 headless before any auxiliary clone. It also remains the operator-controlled escape hatch for a napkin repo on a different host than the work repo, which the same-host trust rule rejects as a declaration. The host resolves its credential; the container clone boundary writes that credential to a session file and retains the clean URL.

- **`LMER_NAPKIN_TOKEN`** - Optional auth token for `LMER_NAPKIN_REPO`. It remains the highest-priority host-side lookup for the napkin URL and falls back to the standard per-host `GITLAB_TOKEN_<host>` / `GH_TOKEN` lookups when unset. Its resolved value lands only in the napkin clone's mode-`0600` container credential file, never in Git argv, its remote URL, or repository config.

- **`LMER_NAPKIN_PATH`** - **Computed and injected by lmer** (not a host input): the in-container path agents write napkin notes to. `/napkin` in separate-repo mode, else `{LMER_WORK_REPO_PATH}/napkin`. Agents and company-level Claude config should always reference `$LMER_NAPKIN_PATH` (and `~/napkin`, which is symlinked to it). Because it is computed rather than read from the host environment, it does not appear in `lmer --show-env` unless also set as a host `LMER_` variable.

- **`LMER_TASKDEF_REPO`** - Optional Git URL (SSH or HTTPS) of a shared taskdef repo. When set, lmer clones it to `/taskdef` inside the container and inserts it into the task-definition search order **between** the work-repo taskdefs and the lmer built-in (i.e. after `{work_repo}/taskdef/`, before `/Agents/global/taskdef`). The taskdef source can equally be declared in the work repo's `_lmer.yaml sources:` or the legacy `sources.yaml` (see [Canonical Source Declarations](#canonical-source-declarations-sourcesyaml)); this variable is then an explicit, **mismatch-checked override** of that declaration rather than the only configuration mechanism. When a `sources.taskdef.repo` declaration also exists: equal after normalization → the env value wins silently, because it supplies the credential for the same source; different → lmer stops and asks interactively which to use, or exits 2 headless before any auxiliary clone. The env var also remains the operator-controlled escape hatch for a taskdef repo on a different host than the work repo, which the same-host trust rule rejects as a declaration. Credential handling matches `LMER_NAPKIN_REPO`: a session file plus a clean retained URL.

- **`LMER_TASKDEF_TOKEN`** - Optional auth token for `LMER_TASKDEF_REPO`. It remains the highest-priority host-side lookup and falls back to per-host `GITLAB_TOKEN_<host>` / `GH_TOKEN` lookups when unset. Its resolved value lands only in the taskdef clone's mode-`0600` container credential file.

- **`LMER_TASKDEF_REF`** - Optional git ref/branch/tag to pin the taskdef clone for reproducibility. Forwarded into the container and passed to the clone checkout. When unset, a `sources.taskdef.ref` declaration in the work repo's `_lmer.yaml sources:` or the legacy `sources.yaml` applies if present (see [Canonical Source Declarations](#canonical-source-declarations-sourcesyaml)), else the repo's default branch is used. Like the repo URL variables, this is an explicit, **mismatch-checked override** of the declared ref — resolution runs per field, so a ref-only mismatch counts: declared ref equal to the env value → the env value wins silently; different → interactive stop-and-ask, or exit 2 headless before any auxiliary clone. And like them, it stays the operator-controlled escape hatch when the declared taskdef source can't be used and the env-var pair (`LMER_TASKDEF_REPO` + this ref) points elsewhere.

- **`LMER_ENV_ISOLATED`** - Boolean (truthy `1`/`true`/`yes`, falsy `0`/`false`/`no`, case-insensitive): when on, a session launch loads **only** its explicit `--env-file` (if one was given) plus already-exported variables, skipping the working-directory `.env` and `~/.lmer/.env` on both the host seeding path and the container merge. A platform-spawned session also drops the default-`.env` keys the daemon inherited and passed through, so an isolated launch cannot be routed by the daemon's `~/.lmer/.env`. This is the env-var equivalent of `--env-only` and the isolation switch for a second identity on a host whose `~/.lmer/.env` is configured for another one (issue #609). It is read from the **exported** environment before any `.env` file loads: a value inside `~/.lmer/.env` or the working-directory `.env` cannot enable it, because those files are exactly what it skips (a value the platform daemon loaded from a `.env` file is likewise ignored). With no `--env-file` it loads no `.env` at all (exported variables only). Host-side only; it is not forwarded into the container. `--env-file` without this variable still loads the default files and now warns when repo-routing or token keys come from a different local file.

- **`LMER_MATRIX_AS_TOKEN`** - Appservice token for the Matrix bridge (`lmer-matrix-bridge`, see [MATRIX-CHAT.md](./MATRIX-CHAT.md)), as installed in the homeserver's appservice registration. Read only by the bridge, which runs **host-side** beside the platform daemon; it is deliberately *not* in the container-env passthrough, because a session container has no use for the bridge's Matrix identity and every use for it if compromised. Never read from `config.json`: a token-shaped key in the `matrix` section is a refusal, not a fallback.

- **`LMER_MATRIX_HS_TOKEN`** - Homeserver token for the same registration, with the same handling. The bridge refuses to start unless all three `LMER_MATRIX_*` variables are set: a bridge with two of them is a bridge that half-works, which is the hardest state to diagnose from the room.

- **`LMER_MATRIX_RECOVERY_KEY`** - Unlocks the Matrix bridge's encrypted crypto-store backup, which lives in the appservice user's own account data. A bridge starting on a host with no store restores from that backup with this key; a bridge that can read neither **refuses to start** and names this variable, rather than minting a fresh device and encrypting to keys nobody in the room holds. Losing both the store and this key costs the bridge its history, not its future.

- **`LMER_BRIDGE_IMAGE`** - Test-only switch for the Matrix bridge's real-container shutdown test (`tests/test_matrix_bridge_shutdown_integration.py`), not read by the CLI or the bridge itself. When set to a built bridge image tag, that test runs the image, stops it, and asserts a clean exit 0 inside the SIGTERM grace window with no SIGKILL escalation (issue #349); when unset, the test skips with an explanatory reason. Meant for the deploy host, where the bridge's config, secrets, and homeserver are real.

- **`LMER_BRIDGE_RUN_ARGS`** - Companion to `LMER_BRIDGE_IMAGE`: extra arguments (shlex-split) appended to the container-run command of the shutdown test — the deployment's volumes, env files, and network flags, which are what let the bridge reach its running state inside the test container. Read only by that test.

- **`LMER_BRIDGE_RUNTIME`** - Companion to `LMER_BRIDGE_IMAGE`: names the container runtime binary the shutdown test drives (`podman`). When unset the test resolves the runtime the way lmer does (`detect_runtime()`, so `LMER_CONTAINER_RUNTIME` applies). Read only by that test.

- **`LMER_RENDER_SOURCE`** - Test/CI-only switch for the render-matrix suite (`tests/test_taskdef_render_matrix.py`), not read by the CLI or the container runtime. When set, every taskdef directory found under the given path is rendered — honoring its root `taskdef.yaml` — against the *current checkout's* built-in base templates: `LMER_RENDER_SOURCE=<clone> uv run pytest tests/test_taskdef_render_matrix.py -q`. This is the contract an external taskdef content repo's CI uses to prove its bodies render against a pinned base (see docs/TASKDEFS.md).

- **`GITLAB_TOKEN`** / **`GITLAB_TOKEN_<sanitized_host>`** - Per-host or generic API token used to authenticate against GitLab hosts (also used by the legacy URL-token-injection path for target repos). Hostname suffix is lowercased, with each dot replaced by `_` and each hyphen by `__` — e.g. `git.example.com` → `GITLAB_TOKEN_git_example_com`, `git-example.com` → `GITLAB_TOKEN_git__example_com`. A hyphenated host's old single-underscore name is refused with a one-time notice naming the new one (see [AUTHENTICATION.md](./AUTHENTICATION.md)). The per-host form applies to exactly the host it names. The **generic** `GITLAB_TOKEN` is the last resort and applies only to the host that issued it: `LMER_GITLAB_TOKEN_HOST` when set, otherwise the host in `LMER_WORK_REPO`. For any other host — and for every host when neither is available — the generic token is **not** used and lmer prints a one-time notice to stderr naming the refused host; clone that repo anonymously or give it its own `GITLAB_TOKEN_<sanitized_host>`. Per-host lookups and the GitHub-family `GH_TOKEN`/`GITHUB_TOKEN` fallbacks are unaffected by this scoping.

- **`LMER_GITLAB_TOKEN_HOST`** - Bare hostname (e.g. `git.example.com`, matched case-insensitively) naming the host the generic `GITLAB_TOKEN` was issued for. Only that host gets the generic token; every other host falls through to "no token" with a one-time stderr notice, which is what keeps a GitLab PAT out of `github.com` (and any other third-party) clone URLs. When unset, the issuing host defaults to the host in `LMER_WORK_REPO`, so a single-host setup needs no configuration. A local work repo has no host, so with one the generic token is used only once this variable names its host. Set it explicitly when the generic token belongs to a host other than the work-repo host. Forwarded into the container, where the same rule governs in-container clones.

- **`GH_TOKEN`** / **`GITHUB_TOKEN`** - Tokens used for GitHub hosts (`github.com`, `*.github.com`, `*.ghe.com`). `GH_TOKEN` takes priority over `GITHUB_TOKEN`. Either is consulted only after a more-specific per-host `GITLAB_TOKEN_<host>` is checked.

- **`LMER_REGISTRY`** - Container registry to pull pre-built images from. Optional; defaults to `ghcr.io/lmer2/lmer` (the project's GHCR registry). Override to point at a self-hosted or mirrored registry. Empty-string values are treated the same as unset and fall back to the default.

- **`LMER_NO_AUTO_BUILD`** - Disable automatic container image building. Accepted truthy values: `1`, `true`, `yes` (case-insensitive). When enabled, LMER will error if the image is not found locally instead of building it.

- **`LMER_NO_PREWARM`** - Boolean (`1/true/yes` on). Skips the post-build pre-warm of podman's `--userns=keep-id` UID remap (issue #351). Read host-side by `lmer_cli.keep_id.prewarm`; the remap then happens at the first session start instead. Not needed on a host that has opted into container root (`LMER_ROOT_USERNS`, or `LMER_CONTAINER_USER=root`): neither remaps, and `lmer build` reads those toggles too, since it has no `--root-userns` flag of its own.

- **`LMER_PREWARM_TIMEOUT`** - Seconds the pre-warm container may take before lmer gives up on it (default `3600`). The remap legitimately runs for minutes on a large image, so this is a wedge guard rather than a deadline; a lapse warns and leaves the remap to the first session start.

- **`LMER_ROOT_USERNS`** - Boolean (`1/true/yes` on, `0/false/no` off, case-insensitive) equivalent of the `--root-userns` chat flag: run as container root under the default rootless-podman map, skipping `--userns=keep-id` and its cold-image UID remap entirely (sub-second start), and suppressing the build-time pre-warm of that remap along with it. An explicit `--user`/`--match-uid` on the command line takes precedence. See the flag's entry under Command-Line Options for the security trade. Read host-side when resolving the container user.

- **`LMER_CONTAINER_RUNTIME`** - Validates/selects the host's container runtime (`podman`, trimmed and case-insensitive). LMER requires Podman exclusively (Docker support was removed); setting `LMER_CONTAINER_RUNTIME=docker` or any other value, or omitting `podman` from `PATH`, raises an error rather than falling back. Host-only: lmer never forwards it into a session container, while the platform container (`lmer platform --container`) sets `LMER_CONTAINER_RUNTIME=podman` and `CONTAINER_HOST` for the `service` addon's `podman-remote` client: it mounts the host's Podman socket at its host path and sets `CONTAINER_HOST=unix://<that path>` (on a rootless host, `/run/user/<uid>/podman/podman.sock`); the image's `CONTAINER_HOST=unix:///run/podman/podman.sock` is only the fallback for a hand-run container.

- **`LMER_PLATFORM_SESSION_ID`**, **`LMER_PLATFORM_RUN_SLUG`**, **`LMER_PLATFORM_INSTANCE`**, **`LMER_PLATFORM_EXIT_FILE`** - **Set by the platform daemon on the `lmer` it spawns**, not operator configuration. The first three become the `io.lmer.platform.session`, `io.lmer.run.slug` and `io.lmer.platform.instance` labels on the session container, which is how a restarted daemon finds its own sessions (and never another platform's), and the session id and slug make up its `--name`; the fourth is where `lmer` records the container's exit code before removing it. Host-only: never forwarded into the container under these names, so a nested `lmer` never mistakes itself for a platform launch. The session id reaches the container as `LMER_USAGE_PLATFORM_SESSION`. See [CONTAINER-LIFECYCLE.md](./CONTAINER-LIFECYCLE.md).

- **`REPO_AUTH_PREFER_SSH`** - When set to a truthy value (`1`, `true`, `yes`), LMER will use SSH URLs for git operations instead of converting them to HTTPS with token authentication.

- **`LMER_HARNESS`** - Which agent harness the session container runs: `claude` (default), `codex`, `pi`, `agy`, or the name of a user-installed harness (see `LMER_HARNESSES_DIR` below). The `--harness` CLI flag takes precedence over the env var; when neither is set, the model name in `LMER_LLM_NAME` can autoselect the harness (word-bounded match: `opus`/`haiku`/`fable`/`sonnet`/`mythos` → `claude`; `gpt`/`codex`/`o3`/`o4` → `codex`; user-harness `model_hints` are checked after the built-ins). Unknown names fail fast on the host with the list of known harnesses. Built-in harness CLIs are packaged as standalone runtime OCI overlay addons (`ghcr.io/lmer2/addons/<name>:latest` from `https://github.com/lmer2/addons`), automatically mounted read-only at session start without needing a base image rebuild. Claude is the full-feature tier; the others are core tier — see [HARNESSES.md](./HARNESSES.md) for the capability matrix, per-harness authentication, and how `LMER_LLM_NAME`/`LMER_REASONING_EFFORT`/`LMER_DANGER_ZONE` map onto each harness. Compared with pre-modular releases, the default `base` image runs Python 3.14 and includes `gh`/`glab` while moving `node`/`npm` (`--addon node`), compilers/CLI utilities (`--variant dev`), and `chrome-agent`/Chromium (`--variant browser`) out of the default image; add those flags when a workspace needs them.

- **`LMER_IMAGE_VARIANT`** - Image stage target to run/build: `core` (minimal OL9 FIPS + Python 3.14 + `git` + `procps-ng` + `/Agents/global/.venv`, used for `lmer platform --container`; build-only, rejected for agent sessions), `base` (default agent session base, adding `gh`, `glab`, `uv`, `sudo`, and session scaffolding), `dev` (compilers + interactive CLI tools), or `browser` (X11/Xvfb/GTK libs + `chrome-agent`, auto-selecting the `chromium` + `node` addons). Overridden by `--variant`.

- **`LMER_INSTALL_MODE`** - Explicit override (`installed` or `developer`, case-insensitive) for `detect_install_mode()`. Used by the containerized platform (`core` image + `platform` addon) so `repo_root_path()` returns `None` instead of `/Agents/global` and spawned sessions do not try to bind-mount container-local source trees on the host. Stripped from spawned agent session containers.

- **`LMER_ADDONS`** / **`LMER_NO_ADDONS`** - Comma-separated runtime OCI overlay addons to mount read-only at `/opt/addons/<name>` (`node`, `claude`, `codex`, `pi`, `agy`, `chromium`, `service`, `platform`) or suppress from auto-selection. Combined with repeatable `--addon` / `--no-addon` flags; transitive dependencies (e.g. `pi`/`codex`/`chromium` → `node`, `platform` → `service`) are included automatically unless explicitly disabled.

- **`LMER_ADDON_PULL`** / **`LMER_ADDON_SOURCE`** / **`LMER_ADDON_REGISTRY`** - Controls runtime addon provisioning: `LMER_ADDON_PULL` (`daily` default, `missing`, `always`, `never`; flag `--addon-pull`) refreshes floating overlays older than 24h with fail-soft offline fallback and a 1-hour backoff after a failed refresh (`--addon-pull always` retries immediately); `LMER_ADDON_SOURCE` (`auto` default, `local`, `registry`) builds addons defined in a checkout's `Containerfile.addons` locally (`platform` in this repo) and pulls standalone floating addons from `ghcr.io/lmer2/addons/<name>:latest`; `LMER_ADDON_REGISTRY` overrides the pull repository with `<registry>/<name>`.
- **`LMER_RELEASE_CHANNEL`** - Which build `lmer platform --container` runs: `release` (default; core and the `platform` addon match this `lmer`'s own version) or `next-release` (core, the `platform` addon and the sessions pinned to the commit the registry's `next-release-core` image names). Case-insensitive; any other value is refused. The `--release-channel` flag wins over it. Read from the shell or `.env` (working directory, then `~/.lmer/.env`) by the launcher; it is not passed to the container with `--env`, though the container's own `lmer` reads `~/.lmer/.env`, where it is harmless. `next-release` needs `LMER_REGISTRY` set to the project's GitLab registry. See `docs/PLATFORM-CONTAINER.md` ("Running next-release").

- **`LMER_HARNESSES_DIR`** - Where user-installed harness definitions live on the host (default: `~/.lmer/harnesses`). Each subdirectory `<name>/` carrying a `harness.json` manifest plus a `runner.sh` defines one additional harness, selectable exactly like the built-ins (which it can never shadow). When the directory exists, the host CLI mounts it read-only into the container at `/lmer-harnesses` and forwards **that container path** in this same variable, so the in-container consumers (runner dispatch, `lmer-supervisor`, `spawn-harness`) resolve the same definitions — don't set this variable to a host path inside a container context. Broken definitions are warned about and skipped, never fatal. See [User-installed harnesses in HARNESSES.md](./HARNESSES.md#user-installed-harnesses).

- **`LMER_HARNESS_CACHE`** - **Set by lmer, read by user-harness runner scripts** (not operator configuration): when the session harness is user-installed, the host mounts a persistent read-write cache volume (host side: `~/.lmer/harness-cache`) and sets this variable to the harness's directory on it (`/lmer-harness-cache/<name>`). The runner uses it for its install-if-missing step (e.g. as an npm prefix) so only the first session pays the install cost. To force a reinstall, remove `~/.lmer/harness-cache/<name>` on the host (`lmer build --update-harness` does not apply to user harnesses).

- **`LMER_MOUNT_LINKS`** - **Internal** (set by lmer and by the platform daemon, consumed by the container entrypoint; not operator configuration and there is no flag for it): the `declared:staged` pairs — comma-separated, each half an absolute container path — that `Ctl/container/setup-mount-links.sh` turns into symlinks before anything else starts. User-harness mounts whose declared path is **below the container home** (credential files and the orchestrator's transcript mount for a declared `session_dir`) bind under `/home/developer/.lmer-mounts` rather than at the path the manifest declared, because a bind mount's missing parent directories are created **root-owned** by the container runtime, and the session runs as `developer` with no-new-privileges — a harness writing a sibling file next to its own mount then fails with EACCES. The symlink is made by the container user, so the parent chain ends up developer-owned. A value you set by hand is honored but unsupported: pairs whose staged path was never mounted, or that name an existing non-empty directory or regular file, are skipped with a warning and never overwrite anything, and where two pairs name the same declared path the first one wins (the later is skipped with a warning).

- **`LMER_REASONING_EFFORT`** - Override the agent's reasoning effort for the session. Accepted values: `low`, `medium`, `high`, `xhigh`, `max`, `auto` (case-insensitive). For claude, `low`/`medium`/`high`/`xhigh`/`max` pass `--effort <level>` to the `claude` CLI. Other harnesses map the value onto their own knob (codex: `model_reasoning_effort`, pi: `--thinking`; `max` maps to `xhigh` where that is the top tier — see [HARNESSES.md](./HARNESSES.md)). When unset or set to `auto`, no flag is passed and the harness uses its own default. Invalid values are ignored with a warning. The `--effort <level>` flag sets it for one launch, winning over an export and a preset's `env`, and refuses an unknown level (exit 2). The vocabulary matches the per-lane dispatch efforts (`LMER_DISPATCH_<LANE>`, below), so the session and lane surfaces accept the same set.

- **`LMER_LLM_NAME`** - Start the agent with a specific model for the session. The value is passed verbatim to the harness's model flag (claude/codex/pi: `--model <value>`) — for claude, model aliases (`sonnet`, `opus`, `haiku`) and full model IDs (e.g. `claude-sonnet-4-6`) both work. The harness itself rejects unknown models, so LMER performs no validation of its own. For pi, models offered by a provider configured in `~/.lmer/pi-providers.json` are valid values too — the provider's current model list is discovered at launch, and a `<provider>/<model>` value naming a configured provider pi does not ship itself is checked against it; every other value (pi built-ins, fuzzy names, `:<thinking>` suffixes) is left to pi to resolve (see [HARNESSES.md](./HARNESSES.md#which-model-names-lmer-checks)). When unset or empty, no flag is passed and the harness uses its default model. When no harness is configured (`--harness`/`LMER_HARNESS` both unset), the model name also autoselects the harness — see `LMER_HARNESS` above and [HARNESSES.md](./HARNESSES.md). Forwarded into the container by the host CLI and applied by the harness runner script (e.g. `libexec/claude-runner.sh`).

- **`LMER_PI_PROVIDERS_FILE`** - Path to the pi provider registry JSON (default `~/.lmer/pi-providers.json`). Each entry defines a self-hosted OpenAI-compatible provider — a `baseUrl`, an `api` flavour, and either the `keyEnv` variable holding its key or a literal `apiKey` for an unauthenticated endpoint. For a container running the pi harness, lmer forwards the provider definitions and the resolved keys (under `LMER_PROVIDER_KEY_<NAME>`, never written to a file); the runner discovers each provider's current models at launch and writes `~/.pi/agent/models.json`. An `LMER_LLM_NAME` of the form `<provider>/<model>` whose configured provider does not offer that model (a provider pi ships itself, such as `anthropic`, is left to pi), or an obvious `apiKey` placeholder, aborts the launch before pi starts; any other model name is pi's to resolve. A provider that is unreachable, rejects its key, or whose `keyEnv` is unset is skipped with a warning, and aborts the launch only when `LMER_LLM_NAME` names it. Where the model list carries no context windows, LiteLLM's `/model/info` supplies them from `max_input_tokens` (best effort; the legacy `max_tokens` output cap is never used). Read host-side only. See [HARNESSES.md](./HARNESSES.md#custom-models-pi).

- **`LMER_MODEL_ALIASES`** - Operator-defined short names for models, as comma-separated `alias=model` pairs: `LMER_MODEL_ALIASES="sol=gpt-5.6-sol,fast=claude-haiku-4-5"`. Set it once in `~/.lmer/.env` and `lmer --model sol` runs `gpt-5.6-sol`. Expansion happens **before harness resolution**, so an alias also selects the harness its real id implies (`sol` → codex) — the alias alone is enough. It applies wherever lmer reads a model name: the resolved `LMER_LLM_NAME` (flag, export, `.env`, or a preset's `env`), each `--agents` preset's model, the model half of a `LMER_DISPATCH_<LANE>` value, and a `spawn-harness --env LMER_LLM_NAME=<alias>` child. Alias names use letters, digits, dot, dash and underscore; model values may contain anything but a comma. Expansion is a **single pass per launch** (`a=b,b=c` gives `a` → `b`, never `c`): the host resolves every value it forwards, so in-container the only name still expanded is one written at spawn time (`spawn-harness --env LMER_LLM_NAME=<alias>`), which the host never saw — a fan-out child therefore runs the same model as the session that spawned it even with a chained table. A **nested `lmer` is a new launch** and resolves the table again, so with a chained table its own inherited `LMER_LLM_NAME` can take a second step; keep a table flat (aliases pointing at real model ids) and the distinction never arises. A name that is not an alias is passed through verbatim (lmer never validates a model — the harness rejects what it does not know), and a malformed entry warns and is skipped so one typo cannot disable the rest of the table. For a lane value, only the model half expands, and only when the suffix is a real effort token — so a colon-bearing model id (`…-v1:0`) is left alone even when its head is an alias. The variable is forwarded into the container, so a nested `lmer` resolves the same names (#309).

- **`LMER_CLAUDE_OUTPUT_STYLE`** - Select a Claude [output style](#output-styles-shipping-one-and-selecting-one-are-separate) for the session. At session start `claude-runner.sh` writes the value into the effective `~/.claude/settings.json` as the `outputStyle` key — after every settings merge, so the launch's own variable is the last word on it. This is the selector a work repo does not get (#252): a style shipped from `/work/agent-files/claude/output-styles/` can be activated from the host environment without editing the lmer tree's `settings.json`. A name that matches no file in `~/.claude/output-styles/` (by file stem or frontmatter `name:`, case-insensitively) and is not a built-in (`default`, `Explanatory`, `Learning`) prints a warning and **is still set** — which names claude resolves is claude's own business, so the check is advisory and never fails the session. Claude-only: codex and pi have no equivalent (see [HARNESSES.md](./HARNESSES.md)).

- **`LMER_DISPATCH_REVIEW`** / **`LMER_DISPATCH_DESIGN`** / **`LMER_DISPATCH_CODE`** / **`LMER_DISPATCH_MECHANICAL`** / **`LMER_DISPATCH_EXPLORE`** - Per-lane model+effort dispatch for Claude **subagent definitions**. Each variable assigns a model (and optionally an effort) to one dispatch lane — the shipped agent def that handles that kind of work: `REVIEW` → `adversarial-reviewer`, `DESIGN` → `designer`, `CODE` → `coder`, `MECHANICAL` → `mechanical`, `EXPLORE` → `explorer` (all under `agent-files/claude/agents/`). Value format: **`<model>[:<effort>]`** — e.g. `LMER_DISPATCH_REVIEW=fable:high`, `LMER_DISPATCH_MECHANICAL=haiku`. The model is a Claude alias (`haiku`, `sonnet`, `opus`, `fable`), a full model ID, or `inherit`; it is passed through verbatim (no allowlist — claude itself rejects unknown models, the `LMER_LLM_NAME` philosophy). The effort, when given after the last colon, must be one of `low`/`medium`/`high`/`xhigh`/`max` (case-insensitive). Parsing rules: surrounding whitespace is trimmed; an empty value counts as unset; the value is split on the **last** colon only when the suffix is a valid effort token, so colon-bearing model IDs (e.g. Bedrock-style `…-v1:0`) pass through intact — an invalid suffix warns and the whole value is used as the model. At session start (`libexec/claude-agent-files.sh` → `lmer_cli.container.dispatch_agents`) a configured lane's agent symlink under `~/.claude/agents/` is replaced by a copy whose frontmatter carries the configured `model:`/`effort:`; an **unset lane keeps today's behavior** — the agent def is linked as-is and inherits the session model. There are no built-in per-lane defaults. Suggested operator settings: `REVIEW=fable:high`, `DESIGN=fable:xhigh`, `CODE=sonnet:high`, `MECHANICAL=haiku`, `EXPLORE=sonnet:low`. **Behavior change note:** `explorer.md` previously hard-pinned `model: sonnet`; that pin is removed, so with `LMER_DISPATCH_EXPLORE` unset the explorer now inherits the session model — set `LMER_DISPATCH_EXPLORE=sonnet` to restore the old behavior. All five variables are forwarded into the container by the host CLI and layer through `.env` files as usual (global defaults in `~/.lmer/.env`, per-project overrides in the project's `.env`).

- **`CLAUDE_AFK_TIMEOUT_MS`** - Enables (and sets, in milliseconds) Claude Code's **AskUserQuestion AFK auto-timeout**: when set, a question the human doesn't answer resolves automatically after the timeout instead of blocking the session forever. This is Claude Code's own variable, not an lmer setting, so it keeps its name (no `LMER_` prefix); lmer only forwards it — both host-exported values and values from a `.env` file reach the container. When unset, lmer applies a default of `300000` (5 minutes) for **Slack-bridged sessions** (any session with a Slack thread target), so an unanswered question times out and the session pings the thread rather than sitting silent; plain terminal sessions get no default and behave as stock Claude Code. `300000` is also the recommended value for other unattended deployments. See also `CLAUDE_AFK_COUNTDOWN_MS` (the on-screen countdown Claude Code shows before the timeout fires) — it can be set the same way via `.env`, but lmer never defaults it.

- **`LMER_HUMAN_IDENTITY`** - Free-form string identifying the human user the session is collaborating with (e.g. `"Jane Doe <jdoe on example.com, jane@example.com>"`). When set, it is forwarded into the container and injected into Claude's system prompt so the model can attribute matching usernames, emails, or handles in PRs, MRs, issues, comments, and commit history to the user. When unset, LMER falls back to the host's `git config user.name` and `user.email` (respecting system, global, and local config). If neither is available, no identity is injected. The injected text is rendered from the Jinja2 template at `prompts/human-identity.md.jinja2` — edit that file to change the wording.

- **`LMER_HOST`** - The short name of the machine sessions run on. It appears in the "Sent by" line under each thread post (see `docs/COMMS.md`, "Who is speaking"), so posts from two machines in one thread can be told apart. When it is unset, LMER uses the first DNS label of the host's name, so `build01.example.com` becomes `build01`. Whitespace is collapsed and the value is capped at 40 characters. The launcher always forwards the resolved value into the session container, because a container sees only its own hostname. A platform run in its own container forwards an exported `LMER_HOST` too (docs/PLATFORM-CONTAINER.md).

- **`LMER_GIT_USER_NAME`** / **`LMER_GIT_USER_EMAIL`** - Override the git identity that commits made inside the container are authored and committed under. By default the container commits under the `~/.gitconfig` it inherits (a one-time copy of the host's, persisted in the container-home and bind-mounted). When either variable is set, the entrypoint exports it as git's native `GIT_AUTHOR_NAME`/`GIT_COMMITTER_NAME` (from `LMER_GIT_USER_NAME`) and/or `GIT_AUTHOR_EMAIL`/`GIT_COMMITTER_EMAIL` (from `LMER_GIT_USER_EMAIL`). The two are independent — set only one and the other half falls back to gitconfig. The override is session-scoped and writes no file: the mounted `~/.gitconfig` is left untouched, so unsetting the variable fully reverts the behavior (no persistent state is mutated). Note that this affects commit authorship, not `git config --get user.name`/`user.email` reads, which still report the gitconfig values. This is distinct from `LMER_HUMAN_IDENTITY`, which controls who Claude attributes repository artifacts to in its system prompt and does not change commit authorship.

- **`LMER_QUICK_GATE_COMMIT`** - When set to a truthy value (`1`, `true`, `yes`, case-insensitive), `gate-commit` skips the test suite (the slowest check) but still runs pre-commit hooks, secret scans, and every other check. Tests are still enforced by standalone `gate-check` and by `gate-push`, so coverage is preserved before code leaves the local repo. Only `gate-commit` reads this variable; `gate-check` and `gate-push` ignore it. Falsy values (`0`, `false`, `no`) and unset both leave tests running, so this can be a transient export that you turn off without `unset`. Useful for iterative commits on a feature branch where you'll run `gate-push` (which runs the suite) before code leaves the repo.

- **`LMER_PUSH_ALLOW_LIST`** - Comma-separated list of push-authorization entries checked before any push leaves a session. Each entry is either a bare `repo` or `repo|refpattern`: the `repo` half is matched by the **grammar in `lmer_cli.push_allow`** (see below); the `refpattern` half is an fnmatch pattern tested against the **fully-qualified target ref** (e.g. `gitlab.example.com/group/project|refs/tags/*` grants tag pushes to that repo, `github.com/group/mirror|refs/heads/main` grants exactly one branch). The field delimiter is `|` because `:` already appears inside the repo half (SSH remotes `git@host:group/proj`, `https://host:port`) and `,` is the entry separator — the same pick-an-unclaimed-separator reasoning as `LMER_MOUNT_FILES`. **Backward-compatibility rule:** a bare entry authorizes **branch refs only** (`refs/heads/*`) — no pre-existing allow list silently gains tag-push rights; tags must be granted explicitly with `repo|refs/tags/*`. Malformed entries (empty half, more than one `|`) are **ignored fail-closed**: an unparseable grant never widens what is allowed. Authorization keys on what the push **changes on the remote**: for a `<src>:<dst>` refspec the `<dst>` side is matched (a branch-only grant can never authorize a refspec landing on a tag), force pushes (`+…`), glob refspecs, and short/ambiguous ref names are refused outright, an unresolvable named remote **fails closed**, a **detached HEAD** (no resolvable current branch) is refused rather than normalized to the bare `refs/heads/` prefix, and a push-by-URL is gated against the URL itself — never skipped. The url checked for a named remote is its **push** url (`git remote get-url --push`), which is where `git push` actually sends refs when `remote.<name>.pushurl` is set. On the **push-by-URL** branch the match is **anchored**: the url is parsed (userinfo only where it may legally appear — inside a `scheme://` authority, or before the host of the scp-like `[user@]host:path` form) and the entry must name the resulting `host/path` or the bare `host`. A **path-only entry does not authorize a push-by-URL** — any forge can serve the same path — so release-style grants that name a URL target must be written `host/path|refpattern`; wildcard and prefix entries are likewise inert on that branch, since neither names the single host git will dial. **Repo-half grammar** (#107), applied to configured remotes: an **exact repo** (`gitlab.example.com/group/project`, or any SSH/HTTPS spelling of it — they are interchangeable), a **whole host** (`gitlab.example.com`, matched exactly, not as a suffix), a **wildcard domain** (`*.example.com` — subdomains only, the `.` boundary enforced so `evilexample.com` never matches, and the apex needs its own entry), a **host + project prefix** (`gitlab.example.com/group`, segment-boundary safe: `group/project` yes, `groupfoo/x` no), or a **legacy host-less project path** (`org/repo` — that path on any host, kept so pre-#107 allow lists keep working; prefer host-qualified entries for new configuration). **IPv6 hosts are written bracketed** (`[2001:db8::1]`, `[2001:db8::1]/group/project`, `https://[2001:db8::1]/group/project`, `git@[2001:db8::1]:group/project.git` — all one identity, host `2001:db8::1`): git requires the brackets outside a `scheme://` URL, and they are what keeps the address's colons apart from the `host:path` delimiter, so the unbracketed spelling is not an entry (`2001:db8::1/group/project` parses as host `2001`) and an unclosed bracket names no host at all. Hosts compare case-insensitively, project paths case-sensitively. This **replaced an unanchored substring test**, so it is strictly tighter for every entry shape that predates it — `group/project` no longer authorizes `https://evil.example.com/mirror/group/project.git`, and `group/proj` no longer authorizes `group/project`. **Every push URL** of the target remote must be granted (`get-url --push --all`: a remote with several pushurls sends the ref to all of them), and a target that does not parse into `host/path` is refused rather than guessed at. The list is **unioned** with the active taskdef's top-level `push_allow` declaration in its `task.yaml`, resolved from the trusted taskdef tiers only — never the agent-writable work-repo tiers (see docs/TASKDEFS.md) — so a taskdef that knows its target can grant the push without operator env configuration. Both outcomes are transparent: a grant names the entry that authorized it and the source it came from, a refusal names the target, every source consulted, and an example entry that would allow the push. A release setup carries two extra entries: one for the **GitHub mirror repo** (authorizing release pushes to the mirror remote) and a `…|refs/tags/*` entry for the GitLab origin (authorizing the `v*` release-tag push, driven through `gate-push --tag`). By default (unset/empty), no repositories are auto-allowed. Read by **three enforcement points**, kept in lockstep by `tests/test_push_allow_grammar_parity.py`: `gates.py` (`run_push_gate`, backing `gate-push`), `hooks/pc.py` (`push_allowed`), and the generated pre-push hook written by `hooks/install.sh` — which is **not self-updating**: re-run `hooks/install.sh` after upgrading, or a checkout installed before #116 keeps a substring-matching hook that refuses `repo|refpattern` entries after `gate-push` has passed (see docs/SCHEMA-GUIDE.md §4). Consumed **in-container**: `lmer` forwards the value it resolved — an exported value, else the `.env` files (cwd `.env`, `~/.lmer/.env`, or `--env-file`), first-wins. **Re-read from `.env` at every spawn (#196, as #467 does for the release credentials):** when the platform daemon took the value from a `.env` file at startup, each spawned session drops that copy and reads the file as it is now, so adding a repository to `~/.lmer/.env` — or removing one — reaches the next platform launch, its spawn-time check and the `gate-push` inside it, without a daemon restart; a value exported in the daemon's shell keeps its precedence.

  `gate-push --inspect-lease refs/heads/BRANCH [--remote NAME]` reads the push transport/host/port and its current commit without pushing or granting authorization; it omits URL userinfo/path/query/fragment and captured Git failure output, and disables inherited Git diagnostic tracing, including configuration-backed Trace2 targets. After explicit human permission for the scoped rewrite, rebased branch updates use `LMER_FORCE_PUSH_EXPLICITLY_APPROVED_BY_USER=1 gate-push --force-with-lease refs/heads/BRANCH OLD_OID [--remote NAME]`. This explicit lease does not bypass the allowlist or normal gates. See [gate-push usage](./GATE-PUSH.md) for the supported targets, service-selector restrictions, fixed source, and failure behavior.

- **`LMER_PUSH_ALLOW_WARNING`** - **Set at spawn time by `lmer` / `lmer_platform.spawn` (not a host input)**: carries the advisory notice when a session starts against a repository that is not covered by `LMER_PUSH_ALLOW_LIST` / taskdef `push_allow` (e.g., read-only tasks such as `review`, unset allow list, or launches explicitly overridden with `--allow-unlisted-push`). `hooks/start.py` renders it in the session's `Task Context:` header so the agent knows up front whether `gate-push` will refuse at the end.

  Spawn-time check (#196): both `lmer` and platform worker spawns (`spawn_session`) evaluate the target repository against `LMER_PUSH_ALLOW_LIST` and the taskdef's trusted `push_allow` before creating the container. The ref the run will push is not known at launch, so the check decides on the **repo half** of each entry only: any well-formed entry naming the repository lets the launch start, whatever its `|refpattern`. When every such entry limits the refs (`…|refs/heads/main`, `…|refs/tags/*`) — none covers an arbitrary branch — a push-delivering launch still starts but carries a notice naming those refs, because `gate-push` keeps testing both halves and refuses a push to any other ref. A **push-delivering** task fails fast (exit 2 / `SpawnError`) when an allow list is configured and no entry names the target repository, unless the override is given; any other task warns and proceeds. A task is push-delivering when its trusted `task.yaml` declares `push_delivery: true` ([TASKDEFS.md](./TASKDEFS.md)); without a declaration the fallback is lmer's canonical names (`develop`, `followup`, `masterplan`, `modernize`, `release`), and `push_delivery: false` opts a task with one of those names out. The override is `--allow-unlisted-push` on `lmer` and `lmer platform spawn`, and `"allow_unlisted_push": true` in the body of `POST /api/sessions`, `POST /api/runs/resume` and `POST /api/runs/answer` (a boolean; anything else is refused). The flag is reserved in a platform spawn's `extra_args`, so the typed field is the only platform route; a platform refusal names it.

- **`LMER_FORCE_PUSH_EXPLICITLY_APPROVED_BY_USER`** - Command-scoped workflow checkpoint consumed by `gate-push --force-with-lease`, not independent authentication of human consent. First obtain explicit human operator permission for the specific history rewrite; only then set exactly `1` for that command. Unset, empty, whitespace, alternate spellings/numbers and every other value refuse before normal gates, source pinning, transport preflight or force-operation network activity. Generic task/development authorization and repository/ref allowlisting alone are insufficient; existing explicit approval for the same scoped action need not be requested again. Never export it for the session, put it in defaults, presets, taskdefs or persistent `.env` files, or automatically enable it after refusal. Set it where the approved command runs, including inside the container; it is not a host/container passthrough setting. Exact `1` only admits the existing checks. Ordinary pushes and read-only `--inspect-lease` do not require it.

- **`LMER_RELEASE_GITHUB_TOKEN`** - Fine-grained GitHub PAT for the release flow: `contents:write` **+ `workflows:write` + `actions:write`** (Actions read and write) on the single GitHub mirror repo. All three are required — release pushes update `main`, which routinely carries `.github/workflows/*` changes GitHub rejects from a PAT without the workflows scope, and push the `v*` tags that trigger `release.yml`; leg 2's step 5 then finds, watches and re-runs that run with `gh run list/view/watch/rerun`, which needs Actions read and write. **Forwarded into the container verbatim, but only for release-taskdef sessions** (host-side gate in `cli.py`: the resolved task id must equal `RELEASE_TASK_ID`, i.e. a `lmer release …` invocation); **every other session seeds the key `None`, making it unforwardable** — a key already present in the container env dict is skipped by both the `.env` merge and the preset seeding, so a PAT sitting in a cwd `.env` / `~/.lmer/.env` / `--env-file` or a preset's env can never leak into a non-release container (the `LMER_NAPKIN_TOKEN` precedent). **Re-read from `.env` at every spawn (#467):** when the platform daemon supplied the value from a `.env` file at startup, each spawned session drops that file-supplied default and lets the file as it is now decide, so rotating the token in `~/.lmer/.env` takes effect without a daemon restart; a value exported in the daemon's shell was never recorded as a file default and keeps its precedence over the file — and when a `.env` file sets it differently, a release launch **warns**, naming the variable and the file (never either value), so the export silently outliving a rotation is visible. Not required for leg-1 release work (version bump, MR), so an unset value is not an error.

- **`LMER_RELEASE_SIGNING_KEY`** - Release SSH signing key for signed release tags (`git tag -s`), delivered as a **path remap**: on the host, the path to the release SSH signing **private key**, consumed **host-side** by `build_release_signing_key_mount`, which bind-mounts the file **read-only** at the fixed container path `/release-signing-key` — the host path never enters the container environment. Inside a release container the variable holds that container path (`/release-signing-key`, point `user.signingKey` at it). Same scoping gate as `LMER_RELEASE_GITHUB_TOKEN`: **provisioned only to release-taskdef sessions and seeded `None` (unforwardable) for every other session.** The mount applies the credential-mount guard (must be a regular file whose resolved path stays under the host home); a *configured* key the guard rejects **aborts the launch** — a release session that cannot sign must not start (the `LMER_MOUNT_FILES` fail-fast precedent) — while an unconfigured key is simply skipped. **Re-read from `.env` at every spawn (#467)**, exactly like the PAT above: a path the daemon baked from a `.env` file at startup is re-read from the file at spawn, so rotating the key in `~/.lmer/.env` needs no restart, while an exported path keeps its precedence (and draws the same disagreement warning when the file names a different path — printed before the missing-key abort, so an export still naming a key a rotation deleted is identified as the cause).

- **`LMER_ANSIBLE_GPG_AGENT`** - Forwards the host **gpg-agent** into `ansible`-taskdef sessions so playbook and ansible-vault work can sign and decrypt with the operator's key **without the secret key ever entering a container**. Set to `auto` to resolve the socket through `gpgconf --list-dirs agent-extra-socket`, or to the socket path outright; unset means the feature is off. What is forwarded is the agent's **extra socket** — the one designed for forwarding: a client reaching the agent through it can sign and decrypt but cannot export or reconfigure keys. `auto` cannot get this wrong, since gpgconf answers with the extra socket by name. An **explicit** path is checked against the agent's **main** socket and refused when it names it — first against gpgconf's own `agent-socket` answer, then, when gpgconf cannot speak for that gpg home, against the name (`S.gpg-agent` with an `S.gpg-agent.extra` sibling beside it). Beyond those two checks an explicit path is **trusted as given**: a socket under an unrelated home, with no `.extra` sibling and unknown to gpgconf, is indistinguishable from a deliberately-placed forwarding socket, so if you name a path by hand, name the extra one. Delivered as a **path remap**: the host socket is bind-mounted **read-only** at the fixed container path `/gpg-agent` (the `SSH_AUTH_SOCK` mechanics), and inside the container the variable holds that container path — the host location never enters the container environment. **Scoped by the resolved task id** (`ANSIBLE_TASK_ID`), exactly like the release credentials above: **provisioned only to `ansible`-taskdef sessions and seeded `None` (unforwardable) for every other session**, so a value in a cwd `.env` / `~/.lmer/.env` / `--env-file` or a preset's `env` can never hand another taskdef a socket to sign with. The gate keys on the **id**, not on the taskdef resolving host-side (the `ansible` taskdef ships from the work repo), so an `ansible` session that draws the advisory unknown-task warning still gets gpg. A **configured but unusable** setup — a path that does not exist or is not a socket, or no usable public keyring — **aborts the launch** with the failing check named: a vault session that cannot decrypt must not start, and a gpg failure deep inside a playbook run is worse to diagnose than a refusal at the door (the `LMER_RELEASE_SIGNING_KEY` fail-fast precedent). An unset variable is not an error. Container-side, the entrypoint provisions `GNUPGHOME=~/.lmer-gnupg` and writes an `S.gpg-agent` redirect file (`%Assuan%` + `socket=/gpg-agent`) — modern gpg derives the agent socket from its own configuration and ignores the environment for it, which is why the redirect file is the mechanism. **Where** that file goes is gnupg's choice, so it is asked rather than assumed: gpg opens `S.gpg-agent` inside its *socket directory*, which is under `/run/user/<uid>/gnupg` when that runtime dir exists and the home directory only as a fallback when it does not, so the entrypoint writes the redirect wherever `GNUPGHOME=… gpgconf --list-dirs socketdir` points (falling back to the home when gpgconf cannot answer). A separate home rather than `~/.gnupg` keeps the session clear of any real keyring; it has no bearing on the socket directory. Pinentry stays host-side: the agent prompts the operator on the host, so no pinentry is needed in the container.

- **`LMER_ANSIBLE_GPG_PUBRING`** - Optional explicit path to the **public** keyring mounted alongside the forwarded agent (decryption resolves a keygrip through it and encryption resolves recipients, so the socket alone is not enough). Unset, exactly two candidates are tried inside the host gpg home (`$GNUPGHOME`, else `~/.gnupg`): `pubring.kbx`, then `pubring.gpg` — **no guessing beyond those**, so a layout neither covers is a named refusal pointing at this variable. Guards: a regular file, a suffix gpg actually reads (`.kbx` or `.gpg` — gpg picks its keyring parser from the file name, so an unknown suffix is refused rather than mounted under a guessed one), and a **resolved** path that stays under the host home **or** under the directory this variable named, so a symlink cannot swing the mount onto a keyring listing recipients the operator never chose. Mounted **read-only** at `/gpg-pubring.kbx` / `/gpg-pubring.gpg` (the suffix rides along), and the container env carries only that remapped path. Same scoping gate and same fatal-when-unusable rule as `LMER_ANSIBLE_GPG_AGENT`. The keyring is public material by construction — a gpg keyring holds no secret key material, which lives in the agent's own key store — and the launcher never runs gpg on the host: the file is mounted as-is.

- **`LMER_NONINTERACTIVE`** - When set to a truthy value (`1`, `true`, `yes`, case-insensitive), declares that no human is attached to the session, so the agent-facing gates in `AGENTS.md` report a gate-worthy problem in their final output instead of ending the turn on an approval question nobody can answer (issue #137). Set it on unattended launches — cron jobs, CI, schedulers — where an approval prompt would otherwise be delivered to nobody and silently drop the session's result. Falsy values (`0`, `false`, `no`) and unset both mean "assume a human is present" — the gates ask normally — so this can be a transient export that you turn off without `unset`. The CLI never infers the value from the launch shape, so an interactive session is never mislabeled. **The variable is the signal, not the delivery:** no lmer path renders an environment value into a model's context, so the rule text travels as the `prompts/non-interactive.md` fragment — appended to the system prompt by `libexec/claude-runner.sh` for claude sessions, written into the global context file by `harness_render_global_context` for codex/pi (the `LMER_PERSIST_AGENT_MEMORY` fragment precedent). Forwarded into the container by the host CLI; the truthy parsing is done by those two shell readers. `spawn-harness` sets `LMER_NONINTERACTIVE=1` on its fan-out children unconditionally (a child harness process has no human by construction, and neither a preset overlay nor an `--env` pair can unset it) and prepends the same rule to every child prompt in-band, since a fan-out child execs its harness binary with no runner script to inject a fragment — so fan-out children need no host-side configuration.

- **`LMER_STATUSLINE`** - Comma-separated, ordered list of the segments the in-container Claude Code status line renders (issue #121). Unset or blank keeps the default `repo,branch,task,ctx` — exactly the pre-existing `group/project @ feature/x | develop | ctx 42%` line. Available segment names (case-insensitive, surrounding whitespace ignored): `repo`, `branch`, `task`, `ctx`, `model` (model display name, e.g. `Fable`), `cost` (session cost, `$1.23`), `5h` / `7d` (subscription usage-limit windows, e.g. `5h 24%` — only rendered when the payload carries `rate_limits`, i.e. on Claude subscription sessions), `effort` (reasoning effort, `eff high`), `duration` (session wall-clock time, `1h03m`), and `lines` (lines added/removed, `+156/-23`). Order in the list is render order; `repo` immediately followed by `branch` joins as `repo @ branch`, all other segments join with ` | `. Unknown names are ignored, a list selecting nothing falls back to the default, and a segment whose data is unavailable is simply omitted — the renderer never errors. The 📦/⚡ indicators are always appended and are not part of the list. Read in-container by `hooks/statusline.py` (via the provisioned `statusLine` command); forwarded into the container by the host CLI, so it can be set host-side or in `.env` files. On the codex harness (issue #122) `libexec/codex-runner.sh` translates the names Codex can show into a `-c tui.status_line=[...]` override: `branch`→`git-branch`, `ctx`→`context-used`, `model`→`model`, `effort`→`reasoning`, `5h`→`five-hour-limit`, `7d`→`weekly-limit` (Codex shows these two as capacity remaining, where the Claude line shows the share used); `repo`, `task`, `cost`, `duration` and `lines` have no Codex item and are skipped. Unset, blank, or nothing translatable adds no override. Codex then shows lmer's default (`model-with-reasoning, git-branch, context-used, five-hour-limit, weekly-limit`) only when lmer provisions `~/.codex/config.toml` from `agent-files/codex/config.toml`; an existing config, a seed (`LMER_CODEX_CONFIG_SEED`) or a work-repo override keeps its own `[tui]` line, or Codex's built-in one (see [CODEX-CONFIG.md](./CODEX-CONFIG.md)). A set value overrides the `[tui] status_line` of any of those. pi has no lmer status line yet.

- **`LMER_PERSIST_AGENT_MEMORY`** - When set to a truthy value (`1`, `true`, `yes`, case-insensitive), the session's agent memory is persisted to the work repo, shared across all task types, targets, and harnesses. **Where a memory lands depends on its `metadata.type`** (schema form, spec D17): `project` memories go to the project's own scope (`<project>/_agents/memory/`), while `user`, `feedback` and `reference` memories go to the instance-wide scope (`_agents/memory/` at the plexus root) shared by every project in that work repo. In a legacy work repo (no `_lmer.yaml`) there is one scope and everything lands under `{host}/{project}/memory/`, byte-identically to before. Restore is automatic: at session start the harness runner (`libexec/claude-runner.sh`, or `harness_restore_memory` for codex/pi) runs `work memory restore`, which copies any saved memory from the work repo into the shared memory directory (`~/.claude/projects/-workspace/memory/` — a harness-neutral store despite the path) before the agent reads it. Persisting back is the agent's responsibility — the agent runs `work memory persist`, which routes each memory to its scope by type, **merges** it into that scope, updates the scope's own `MEMORY.md` index, and commits and pushes. **Persist merges rather than mirrors:** restore records what it handed this session, and persist only deletes — or overwrites — a file when this session has something to say about it. A file it was given and then removed is deleted; a file it was given, still holds unchanged, and that has since changed in the work repo is left alone in both directions. A memory another session wrote — one this session never saw — is never deleted, and the index is merged line-wise on the same rule, so a session can neither drop an entry it never had nor resurrect one another session retired. The scope's own `MEMORY.md` is then reconciled with the scope's live files and its retirement state: a live memory file with no entry gains a generated one, and an entry whose file is gone is tombstoned in place as `archived <date>` (never silently dropped), while headings, hand-written commentary and the tombstones `work memory forget` wrote are kept byte-identical. **The index has a load budget (issue #435):** a harness loads only the head of `MEMORY.md` at session start (Claude Code: 200 lines or 25 KB; declared once as `memory_index_limit` on the claude harness in `src/lmer_cli/harness.py`), so every persist prints the loaded index's size against that budget, and restore warns when it is over. A scope may be **split**: `MEMORY.md` becomes a map of one line per area, and entry lines live in `areas/<slug>.md` indexes (links `../<file>.md`), which merge, tombstone and reconcile like `MEMORY.md`. In a split scope persist moves an entry line left in the map into its area (the memory's `metadata.area`, else `areas/unsorted.md`) and generates missing entries there, never in the map. A flat index over the budget is warned (as is any load that includes a flat scope's index); when every scope with an index is split, a persist that would grow an over-budget map is refused and leaves the work repo untouched. Persist never splits a flat scope: area indexes are ignored there, since splitting is a deliberate migration. **The restore baseline is keyed by the launch's own session id** — the schema-2 uid, or the schema-1 timestamp id — so a manifest recorded under another session is not a baseline at all. Persist pulls the published branch first, **fast-forward only**, so the merge sees what siblings have already published rather than colliding at the post-commit rebase; a pull that cannot fast-forward changes nothing and is reported. Every deletion is printed with its path, and the persist ends with a count. With no restore manifest (an older container, or a restore that did not run) persist deletes nothing at all: it lists the paths it did not propagate, and `work memory persist --allow-unbaselined-delete` carries exactly those deletions on such a first persist. That first persist records a baseline, so a later removal is a normal `work memory forget`. A publication conflict aborts the rebase cleanly and **takes this persist's local commit back** (drop-and-roll-back, never `--hard`), leaving **upstream's** version of each conflicting memory as a `<stem>.conflict-<sid>.md` copy beside the agent's own file to reconcile before the next persist. Two further safeguards: a scope this session routed nothing to is left untouched rather than emptied, and restore merges both scopes back into one directory, project over instance. In legacy form it is the single-directory copy it has always been. Claude Code reads the directory natively; codex/pi sessions get the read/write/persist contract injected into their global context file (the `prompts/agent-memory.md` fragment — see [HARNESSES.md](./HARNESSES.md)). Falsy values (`0`, `false`, `no`) and unset both disable the feature, in which case both `work memory` subcommands are no-ops. Parsed via `get_bool_env` and forwarded into the container by the host CLI. The memory directory path can be overridden for non-standard layouts/tests with `LMER_AGENT_MEMORY_DIR`. **Platform assistant sessions are the one exception:** the platform blanks this variable for the sessions it spawns with `kind="assistant"`, because the assistant's memory is host-local operational state that must not reach the shared work repo — it persists instead through a host mount of `~/.lmer/platform/assistant-memory/` (see [PLATFORM-QUICKSTART.md](./PLATFORM-QUICKSTART.md#ratchets-memory)). Worker sessions are unaffected. See [Work repository publication and recovery](./WORK-REPO-SAFETY.md) for Git state checks, conflict-marker protection, verified pushes, and recovery.

- **`LMER_SESSION_METADATA`** - **Set by lmer, not a host input**: a JSON object describing one launch on a schema-2 work repo — operator, hostname, harness, model, reasoning effort, resolved config, the launching process (`launcher`), and, once inside the container, the harness `pid`, `started_at` and `execution_hostname`. The host CLI composes it from the launch it resolved and the platform API's `session_metadata` request field; `spawn-harness` re-composes it for each unattended child. Recorded into the session record by `work session-start` after scrubbing: values under secret-looking keys, any value this process holds in a secret-named environment variable, and token-shaped strings (known provider prefixes, AWS key ids, PEM private keys) are replaced by `***REDACTED***`. Must parse as a JSON object, otherwise the session start is refused. See [SCHEMA-V2.md](./SCHEMA-V2.md).

- **`LMER_SOURCE_SESSION_ID`** - On a schema-2 work repo, the UID of the prior execution whose record supplies read-only context for this one (goal, phase, open question, ledger and release checkpoints). Set from `lmer --session UID` / `--source-session UID` and from the platform's resume and answer calls; never inherited ambiently (`spawn-harness` strips it from every child's environment). The new session always writes its own fresh record; the source's bytes are never modified. On a schema-1 tree it is not read.

- **`LMER_ALLOW_UNSIGNED_SOURCE`** - The exact source UID a caller acknowledges as continuable although that source recorded no `session_end`. Set from `lmer --allow-unsigned-source UID` and the platform's `allow_unsigned_source` request field; compared by equality with `LMER_SOURCE_SESSION_ID`, so a boolean or another session's UID grants nothing and the launch is refused with a needs-decision message. Stripped from unattended children like the source UID.

- **`LMER_SESSION_IS_SOURCE`** - **Internal host→container handshake**: `1` marks the `LMER_SESSION_ID` the host passed from `--session` as a source candidate rather than the writer identity. On a schema-2 tree the container reads that id as `LMER_SOURCE_SESSION_ID` and mints a fresh writer UID; on a schema-1 tree the established `LMER_SESSION_ID` behavior is unchanged. Not meant to be set by hand.

- **`LMER_WORK_REPO_TRANSACTION_OWNERS`** - **Internal, written by the `work` CLI's checkout lock**: a JSON map of lock file path → owning pid, exported while a work-repo transaction (commit, claim, memory transition) holds the checkout. A Git hook spawned by that transaction inherits it, and a `work` write from inside the hook then parks its paths as a pending commit instead of waiting on the Git process that is itself waiting on the hook. Cleared when the transaction ends; a stale inherited token is checked against the real lock before it is honored. Never set it by hand.

- **`LMER_RUN_STATE_GUARD`** - Kill switch for the **run-state compliance Stop hook** (`hooks/run_state_guard.py`), which blocks a stop while the run state is missing its phase, goal, or name — or the run dir carries uncommitted/unpushed changes, or the session has landed gate-commits without recording any execution-ledger row (`work ledger set`) — and replies with the exact `work` commands to fix it. Parsed via `get_bool_env`: unset or truthy (`1`, `true`, `yes`, case-insensitive) leaves the guard **enabled** (the default); set `LMER_RUN_STATE_GUARD=0` (or `false`/`no`) to disable it entirely. The guard is fail-open — any error in its own checks lets the stop proceed — so the kill switch exists to opt out of the nudges, not to work around hook failures. Forwarded into the container by the host CLI.

- **`LMER_FANOUT_CHILD`** - Set to `1` by `spawn-harness` on every fan-out child, after the preset overlay and `--env` pairs so neither can unset it (issue #323). It marks a process whose captured output is only its last turn, so `hooks/run_state_guard.py`, `hooks/slack_reply_guard.py` and `hooks/signal_guard.py` return without a decision: a Stop block there would replace the child's findings with its reply to the hook. Separate from `LMER_NONINTERACTIVE`, which a cron or scheduled top-level session also carries and which gets those three nudges (the signal reminder only when `LMER_ASK_DIR` is set). It also makes `spawn-harness` exit 2 (`nested fan-out is disabled`) in that process and in everything started below it, because the check reads each ancestor's start-time environment. Not a host input: nothing forwards it, and setting it by hand on a top-level session switches those guards off and disables `spawn-harness` there. Parsed with `get_bool_env` semantics.
- **`LMER_USAGE`** / **`LMER_USAGE_CHECKPOINT_SECONDS`** / **`LMER_USAGE_IDLE_SECONDS`** - The run's own AI-usage record (`<run dir>/ai-usage/<session-id>.yaml`, issue #647; see [USAGE-TRACKING.md](./USAGE-TRACKING.md)). `LMER_USAGE` is parsed with `get_bool_env`: unset or truthy writes the record (the default), `0`/`false`/`no` turns it off. `LMER_USAGE_CHECKPOINT_SECONDS` is how often the container's runner checkpoints the record (default `900`; it rewrites the file only when its counters changed, commits just that file, and skips a tick while a gate is running). `LMER_USAGE_IDLE_SECONDS` is the longest gap between transcript records that still counts as active time (default `300`). A non-numeric or non-positive value falls back to the default. Read in-container by `work usage` and the runner; forwarded into the container by the host CLI.
- **`LMER_SIGNAL_GUARD`** - Kill switch for the **signal-reminder Stop hook** (`hooks/signal_guard.py`, issue #289), which reminds an orchestrated session (`LMER_ASK_DIR` set) that ends a turn on an unreported milestone to run `lmer-signal "<what happened>"`. It blocks the stop when the turn shows milestone evidence — a successful milestone-shaped command in the transcript (`gitlab-review --create-mr`/`--review-file`/`--reply-thread`, `github-review --review-file`, `work state set --status=complete`), a `gate-push` result record (a blocked or failed push gets its own reminder that no signal clears; see [GATE-PUSH.md](./GATE-PUSH.md)), or a run record reporting itself complete — and no signal-equivalent act: a successful `lmer-signal` after that milestone, a newer signal file in the channel dir (only when the transcript shows no signal of its own — ordered evidence wins), or a newly opened `lmer-signal ask` question (an asking turn already notifies the orchestrator; the suppression is bounded to the stops right after the question is posted, since an agent is expected to keep working while it waits). The GitLab/GitHub post-review wrappers are deliberately absent from transcript inference: they call `lmer-signal` themselves only after a successful post, which is stronger evidence than parsing a wrapper-shaped command. It **never signals on the agent's behalf** — a signal must keep meaning a milestone, so the hook reminds and the agent decides. Fires once per distinct milestone, capped at 3 per session via a `/tmp` marker keyed on `LMER_SESSION_ID`; `spawn-harness` fan-out children (`LMER_FANOUT_CHILD`) are skipped entirely, because a `claude -p` child's only output is its last turn and a Stop block would replace the result its parent is waiting for. Detection is a list of known command spellings, not a classifier: a milestone reached through a slash command, a subagent, or an MCP tool is invisible to it, so silence from this hook means "nothing to report", never "nothing happened". Parsed via `get_bool_env`: unset or truthy (`1`, `true`, `yes`, case-insensitive) leaves the guard **enabled** (the default); set `LMER_SIGNAL_GUARD=0` (or `false`/`no`) to disable it entirely. The guard is fail-open — any error in its own checks lets the stop proceed — so the kill switch exists to opt out of the nudges, not to work around hook failures. Claude-harness only, like every Stop hook; codex and pi runs have no mechanical signal reminder (see [HARNESSES.md](./HARNESSES.md)). Forwarded into the container by the host CLI.

- **`LMER_GATE_INFLIGHT_GUARD`** - Kill switch for **gate-in-flight coordination** (issue #201). A gate command (`gate-check`, `gate-commit`, `gate-push`) and `work verify` hold a marker for the whole time they run; while one is live, every work-repo durability commit (`work commit`, and the implicit pushes in `work state set` / `log` / `goal` / `artifact` / `ledger set`) **defers** instead of committing — it leaves the files on disk, records a `commit_deferred` event on the run, and exits 0 — and the Stop hook (`hooks/run_state_guard.py`) suppresses its push nudge for that window. Without this, a session that gates in the background and yields mid-run has its own mandated `work commit` sweep tracked run-dir files into a commit underneath the running suite, which then fails the `/work` isolation guard in `tests/conftest.py`. Parsed via `get_bool_env`: unset or truthy (`1`, `true`, `yes`, case-insensitive) leaves the coordination **enabled** (the default); set `LMER_GATE_INFLIGHT_GUARD=0` (or `false`/`no`) to restore the pre-#201 behavior, in which those commits land immediately regardless of a running gate. Markers are still written when the switch is off — only the consumers stand down. Deferral is bounded by the gate's life, so the push nudge returns (and still refuses the stop) as soon as the gate ends. The test suite holds a `pytest-suite` marker of its own, so bare `pytest` runs get the same deferral coverage as gate-command runs; and while any marker is live, **bare** work-repo writes (`work log`, `work event`, the file writes behind `work state set`) journal themselves beside the markers with a process-ancestry verdict, letting the suite's leak guard excuse the launching session's own writes instead of failing the run (issue #233). The kill switch covers that journaling too. Forwarded into the container by the host CLI; see [RUN-STATE.md](./RUN-STATE.md) §2.

- **`LMER_GATE_LOCK_DIR`** - Directory holding the gate-in-flight markers described above (default `/tmp/lmer-gate-inflight`, or `/tmp/lmer-gate-inflight-<euid>` when that path belongs to another user or is a symlink — and from then on whenever that per-uid directory exists and is ours, so removing the foreign default cannot flip readers back; one `0600` `<pid>.json` file per holding process, in a `0700` directory the current uid must own — any other directory, and any file in it owned by another uid, is ignored, so its markers neither defer anything nor get written). Read at call time, so it can be redirected after the process starts — the test suite points it at a tmp dir via an autouse fixture so tests exercising the commit paths are not deferred by the very `gate-check` running them. A marker counts only while its pid is alive; dead markers are pruned on the next read, and a six-hour age cap (measured from the file's mtime when the marker carries no start time) exists solely as a pid-reuse backstop (never as a gate timeout — a cap that could expire under a running gate would reintroduce the bug it prevents). Forwarded into the container by the host CLI.

- **`LMER_GATE_NO_FASTPATH`** - Kill switch for the gate's **text-only fast path** (issue #269). When every path a change touches is prose, `gate-check` runs the tests the project declared under `tests.text_diff_subset` in `.lmer/gate-check.yaml` instead of the whole suite; a project that declares nothing gets the full suite, always. Set to `1` (or `true`/`yes`) to run the full suite regardless. See [GATE-FASTPATH.md](./GATE-FASTPATH.md).

- **`LMER_GATE_CI_BASELINE`** / **`LMER_<TASK>_GATE_CI_BASELINE`** / **`LMER_<TASK>__<REPO>__GATE_CI_BASELINE`** - Turns on CI baseline reuse for `gate-check --baseline` (issue #452), the initial clean-state gate of a development run. It can be set for every session, for one taskdef (`LMER_DEVELOP_GATE_CI_BASELINE`), or for one taskdef on one repository (`LMER_DEVELOP__AGENTS_GLOBAL__GATE_CI_BASELINE`), and is read most specific first on the ladder described under **Scoped container resources** below. The same naming, blank/invalid fall-through and tier rules apply. It accepts `1`/`true`/`yes` or `0`/`false`/`no`, case-insensitive, and the default is off. An explicit off at a specific tier beats an on at a broader one. The launching CLI resolves the ladder and passes **one resolved** `LMER_GATE_CI_BASELINE` (`1` or `0`) into the session container, which is the only value the gate reads. On means the gate may skip the local suite when CI already passed the project's declared lint and test jobs on the exact starting commit. It also needs a `ci_baseline` coverage mapping in the work repo's project info, which declares which jobs count, and a bounded smoke check must pass. Off makes `gate-check --baseline` identical to `gate-check`. See [GATE-CI-BASELINE.md](./GATE-CI-BASELINE.md).
- **`LMER_CI_BASELINE_TOKEN_<sanitized_host>`** - Optional read-only evidence token for `gate-check --baseline` and `--print-pins` (issue #582). The host is sanitized as for `GITLAB_TOKEN_<host>`, and there is no generic form. When it is set and not blank, every CI evidence read for that host uses it instead of the run token. That lets a Developer run account reuse CI, because GitLab answers the pipeline-variables read 403 below Maintainer. Use a project access token (or a group access token for several projects) with the Maintainer role and the `read_api` scope only. A Maintainer can read CI/CD variable values, so treat it as a secret at that level. When it is unset, the run token is used as before. Put it in `~/.lmer/.env`: `.env` files reach the session container, and a host-shell export alone does not. Never put it in the lmer checkout's `.env`, which developer mode mounts into every session. The launching CLI passes it only into sessions whose resolved `LMER_GATE_CI_BASELINE` is on, so turn the baseline on with a task-scoped form (`LMER_DEVELOP_GATE_CI_BASELINE`): the bare global `LMER_GATE_CI_BASELINE=1` delivers the token to every session that no narrower tier switches off. The gate prints and records only its name. See [The evidence token](./GATE-CI-BASELINE.md#the-evidence-token).
- **`LMER_GATE_NO_CACHE`** - Kill switch for the gate's **test-result cache** (issue #269). A passing suite is recorded under a key covering the tree, the uncommitted state, the pytest invocation, the interpreter, its installed distributions and the environment, and a later gate composing the same key reuses that pass instead of re-running; only passes are cached, and anything the key cannot compute means no read and no write. Set to `1` (or `true`/`yes`) to re-run the suite and record nothing. See [GATE-FASTPATH.md](./GATE-FASTPATH.md).
- **`LMER_GATE_NO_PARALLEL`** - Set to `1` (or `true`/`yes`) to select the normal test runner instead of a work-repo parallel override. Forwarded into the container. It does not skip tests or alter custom test commands. See [GATE-FASTPATH.md](./GATE-FASTPATH.md#parallel-test-runner-overrides).

- **`LMER_TESTS_WAIT_SCALE`** - How much to stretch every wall-clock bound in lmer's own connector and work-repo transaction test family (issue #480; the `FAMILY` list in `tests/test_timing_budgets.py`). A number between `1` and `32`; unset means `1`. `ci/gate-tests.py` sets it to the worker count whenever it adds `-n` to the parallel gate invocation, so a four-worker run gives every wait four times its base value; a hand-set value is never overwritten, which is how a loaded host is reproduced. Anything outside that range — including `0` and a misspelling — fails collection rather than falling back silently. It affects nothing outside `tests/`; it is forwarded into the container because that is where the suite runs. See [GATE-FASTPATH.md](./GATE-FASTPATH.md#tests-that-wait-on-real-processes).

- **`LMER_GATE_CACHE_DIR`** - Directory holding those recorded passes (default `/tmp/lmer-gate-cache`; one `0600` JSON file per key in a `0700` directory, storing digests and variable names but never a value). Read at call time, so it can be redirected after the process starts. `/tmp` is the default on purpose: a cached verdict describes a tree *and* the environment that ran it, so it must not outlive the container. See [GATE-FASTPATH.md](./GATE-FASTPATH.md).

- **`LMER_GATE_PUSH_RESULTS_DIR`** - Directory of the per-session gate-push result files, `<LMER_SESSION_ID>.jsonl` (default `/tmp/lmer-gate-push-<euid>`, owner-only). `gate-push` appends one record per push attempt, and the signal-reminder Stop hook reads it (issue #706; see [GATE-PUSH.md](./GATE-PUSH.md)). Read at call time. The test suite redirects it so test pushes never reach the live session's file. A relative value resolves against each process's own working directory, so `gate-push` and the hook can disagree on it: set an absolute path. There is no reason to set it in normal use.
- **`LMER_PRECOMMIT_CACHE_DIR`** - Directory holding the separate, short-lived full-`--all-files` pre-commit pass cache (default `/tmp/lmer-precommit-cache`). It follows the same owner-only file/directory rules and is forwarded into the container, where the gate runs. Reuse remains off unless the work repo's project info opts the repository in. See [GATE-FASTPATH.md](./GATE-FASTPATH.md).

- **`LMER_MASTERPLAN`** - When set to a truthy value (`1`, `true`, `yes`, case-insensitive; parsed via `get_bool_env`), the session runs the **masterplan** workflow (brainstorm → plan → execute → finish, on top of superpowers). Setting `LMER_TASK=masterplan` implies it, and a taskdef can declare the need itself via `masterplan: true` in a per-task `task.yaml` (see docs/TASKDEFS.md) — so this toggle is mainly for one-off enabling of masterplan on top of a task whose taskdef does not declare it. When active, `libexec/claude-runner.sh` at session start runs `libexec/masterplan-enable.sh --gated`, which installs `superpowers@claude-plugins-official` and then installs/enables the masterplan plugin from the first existing mirror in `LMER_MASTERPLAN_MIRROR_CANDIDATES` (see below; default order: taskdef repo, then the deprecated work-repo mirror in its schema-form `_agents/mirrors/` spelling, then in its legacy bare `mirrors/` spelling) via `claude plugin marketplace add` → `plugin install` → `plugin enable masterplan`, and exports `MASTERPLAN_RUNS_DIR` (see below). The same script without `--gated` is the mid-session on-demand path: it forces enablement in a running session, persisting the environment via `~/.bashrc.d/masterplan-env.sh` (the parent claude process cannot be re-enved), after which one `/reload-plugins` from the user activates the plugin. Every step is idempotent and non-fatal — provisioning failures warn and continue rather than aborting the session, leaving the standalone `claude` image vanilla with no plugins baked in so plain sessions pay no runtime cost. Because the runtime `settings.json` starts as a read-only symlink, the provisioning step materializes it into a writable regular file before the `claude plugin` calls; the path is overridable for non-standard layouts/tests with `LMER_SETTINGS_FILE`. Falsy values (`0`, `false`, `no`) and unset both disable the toggle itself — they do not veto `LMER_TASK=masterplan` or a taskdef's own `task.yaml` declaration. Forwarded into the container by the host CLI.

- **`MASTERPLAN_RUNS_DIR`** - Set **by lmer inside the container** for masterplan sessions (not a host input): the bundle root masterplan writes to, computed as `<current-run-dir>/masterplan` where the run dir comes from the run-state kernel (`work_repo.run_state.run_dir()`). That puts masterplan's bundle inside the lmer run directory alongside the run's own `state.yaml`, so masterplan artifacts are captured with the rest of the run. In schema form the run dir IS this launch's session dir, so the bundle is **flat**: one bundle per session directory, at `<session-dir>/masterplan/`, with no `<mp-slug>/` level under it and nothing ever written at the `_runs/<slug>/` grouping level (docs/SCHEMA.md, [Sessions and runs](./SCHEMA.md#sessions-and-runs)). Its internals stay opaque to lmer — a foreign writer's tree, named rather than inspected — and the well-known artifacts (`spec.md`, `goals.md`, `plan.md`, `plan.html`, `retro.md`) are surfaced as relative symlinks at the session-dir root. A legacy tree keeps `runs/<slug>/masterplan/`. It is not LMER-prefixed because it is masterplan's own configuration variable (honored by masterplan's `lib/paths.mjs`); lmer only computes and exports it. Only set when the run dir is resolvable — the repo target must be known (`LMER_REPO_HOST`/`LMER_REPO_PROJECT`), and in a schema-form work repo the manifest and its registry must be readable; otherwise provisioning is skipped. Mid-session enablement (`masterplan-enable.sh` without `--gated`) persists it via `~/.bashrc.d/masterplan-env.sh` instead of the process environment, and its `--repo-host`/`--repo-project` flags can supply a repo target for a session launched without one.

- **`LMER_MASTERPLAN_MIRROR_CANDIDATES`** - Colon-separated list of masterplan plugin-mirror directories consulted by `libexec/masterplan-enable.sh` (default `/taskdef/mirrors/masterplan:/work/_agents/mirrors/masterplan:/work/mirrors/masterplan`): the first *existing* candidate is used for `claude plugin marketplace add`; when none exist the last candidate is attempted anyway (its failure warns and continues, preserving the historical fail-soft behavior for the work-repo mirror). The taskdef repo is the mirror's canonical home, so resolving to anything but the first candidate warns, and the warning names the form that was hit: the two work-repo entries — the schema-form `_agents/mirrors/masterplan` (lmer schema, D18) and the legacy bare `mirrors/masterplan`, kept last so the blind fallthrough lands where it always has — carry the deprecation warning telling the operator to configure `LMER_TASKDEF_REPO` with a repo shipping `mirrors/masterplan` (the legacy spelling additionally points at the `_agents/mirrors/` rename); both keep working. A custom candidate that is neither work-repo path (the work repo being `LMER_WORK_REPO_PATH`, default `/work`) is only reported as not being the canonical (first) candidate. Forwarded into the container by the host CLI.

- **`LMER_SETTINGS_LOCAL_FILE`** - Path to the personal `settings.local.json` whose `permissions.allow`/`deny` `libexec/claude-runner.sh` merges into the effective settings file (`LMER_SETTINGS_FILE`, default `/home/developer/.claude/settings.json`); default `/home/developer/.claude/settings.local.json`, an override for non-standard layouts/tests, and a path that does not exist simply means no merge. Like `LMER_SETTINGS_FILE` and `LMER_AGENT_MEMORY_DIR`, this is an **in-container seam** read only by the runner script — the host CLI does not forward it, so a host `export` never reaches it; it crosses only when a `.env` file (or a preset's `env`) carries it.

- **`LMER_CHROME_AGENT_REGISTRY`** - Path to captivus's own instance registry (default `/tmp/chrome-agent/registry.json`). `bin/chrome-agent-launch` reads it to pin a new browser to a pid, and `hooks/chrome_agent_sweep.sh` re-reads it to confirm that pid still holds the instance before stopping it — captivus reuses instance names, so a name alone cannot identify a browser. A **test seam**, not configuration; a path that does not exist means no instance can be confirmed and the sweep stops nothing.
- **`LMER_CHROME_AGENT_LEDGER_DIR`** - Directory holding the per-session records of which chrome-agent browsers a session launched, written by `bin/chrome-agent-launch` and read by `hooks/chrome_agent_sweep.sh` at `SessionEnd` (default `/tmp/chrome-agent-lmer`; one `<harness-pid>-<starttime>.instances` file per session). A **test seam**, not configuration: `tests/test_chrome_agent_sweep.py` points it at fixture ledgers. Like `LMER_MCP_FILE` it is an in-container seam — a host `export` does not reach it — and a directory that does not exist simply means the sweep finds nothing and exits 0.
- **`LMER_MCP_FILE`** - Path to the base `.mcp.json` that `libexec/claude-runner.sh` merges personal MCP servers into, rewriting it in place (default `/home/developer/.mcp.json`); an override for non-standard layouts/tests, and an in-container seam like `LMER_SETTINGS_FILE` — a host `export` does not reach it, only a `.env` (or preset `env`) entry does.

- **`LMER_MCP_LOCAL_FILE`** - Path to the personal `.mcp.local.json` whose `mcpServers` are merged into the file above (default `/home/developer/.mcp.local.json`); an override for non-standard layouts/tests, a path that does not exist simply means no merge, and — like the two above — an in-container seam a host `export` does not reach.

- **`LMER_CLAUDE_CONFIG_FILE`** - Path to the claude config `libexec/claude-runner.sh` pre-trusts folders in at every session start (default `/home/developer/.claude.json`, the host file's bind-mount destination). The runner merges `projects["<resolved path>"].hasTrustDialogAccepted = true` into it for claude's cwd and for every folder the runner itself passes with `--add-dir` (`$LMER_GLOBAL_DIR`, `/Agents/global` or `/workspace`, by branch; none in self-dev), so neither Claude Code's folder-trust dialog nor its per-added-folder prompt (Claude Code 2.1.326 and later) blocks a session. The `/workspace` branch adds the cloned repository, which is already trusted as claude's cwd (since #415), so its record adds no trust. All paths go in one write, and a config that already trusts every one of them is not written at all. No folder named by the repository, the task or extra `claude` arguments is pre-trusted. When the file does not exist or is empty it seeds one carrying those entries plus `hasCompletedOnboarding` (the first-run wizard would otherwise block instead; an empty config is what a failed write leaves behind, and seeding is how it recovers). An existing config keeps every other key, including the user's own onboarding and auth state. An in-container seam like `LMER_SETTINGS_FILE` and `LMER_MCP_FILE` — a host `export` does not reach it, only a `.env` (or preset `env`) entry does.

- **`LMER_WORK_AGENT_FILES_ROOT`** - Root of the work repo's agent-files tree, read by `libexec/harness-common.sh` (codex/pi config provisioning via `harness_provision_config`, Pi prompt-template rendering) and by `libexec/claude-runner.sh` (the work-repo skills, commands, agents and output-styles Claude links, and the work `settings.json` it merges). Taken as-is: the value is used verbatim as the root, and when the path does not exist the work agent-files tree is simply blank — there is no fallthrough to `_agents/` or `agent-files/`, so an override pointing nowhere yields no work-repo agent files at all rather than the default tree (this is what isolates the runner tests from `/work`). Empty behaves like unset. When unset, the tree is resolved per harness leaf (`claude`, `codex`, `pi`, …) under `LMER_WORK_REPO_PATH` (default `/work`): `_agents/<leaf>` when it exists (lmer schema, D18), else the legacy `agent-files/<leaf>`, else blank; when both exist the schema form is read and a one-line notice names the ignored legacy copy. An override for non-standard layouts and tests; like `LMER_SETTINGS_LOCAL_FILE`, this is an **in-container seam** read only by the runner scripts — the host CLI does not forward it, so a host `export` never reaches it; it crosses only when a `.env` file (or a preset's `env`) carries it.

- **`LMER_MOUNT_FILES`** - Comma-separated list of explicit per-file mounts, each entry using the `--mount-file` grammar `host:container[:mode]` (comma is the entry separator so it does not collide with the `:` field separator, cf. `LMER_TASKDEF_PATHS` choosing its own separator for the same reason). `host` gets `~`/`$VAR` expansion and must resolve to an **existing file**; `container` must be an **absolute** path; `mode` is `ro` (default) or `rw`. Env entries are applied **before** `--mount-file` flags, so a persistent `.env` sets a baseline an ad-hoc flag can override; when two entries target the same container destination, last wins and a warning is emitted. Any invalid entry **aborts the run** — fail-fast is deliberate and stricter than the skip-and-warn mount builders (external taskdefs, uv cache), because these entries are typically credentials (e.g. a kubeconfig) and silently launching without one only surfaces as confusing downstream auth failures. Files are bind-mounted as-is, never copied; SELinux labeling is applied automatically when enforcing. This is a **host-side** variable read by the launching CLI; it does not need to reach inside the container.

- **`LMER_MOUNT_UV_CACHE`** - When set to a truthy value (`1`, `true`, `yes`, case-insensitive), the host's `uv` cache directory is bind-mounted read-write into the container at `/home/developer/.cache/uv`, so `uv sync` / `uv pip install` invocations in the target repo reuse already-downloaded wheels instead of re-fetching them every session. The host path is resolved using uv's own rules: `$UV_CACHE_DIR` first, then `$XDG_CACHE_HOME/uv`, then `~/.cache/uv` on Linux or `~/Library/Caches/uv` on macOS. Falsy values (`0`, `false`, `no`) and unset both disable the mount. If the host cache directory doesn't exist, lmer prints an info message and continues without the mount. Parsed via `get_bool_env`. This is a **host-side** variable read by the launching CLI; it does not need to reach inside the container.

- **`LMER_CLONE_CACHE`** - Toggle for the **persistent git clone cache** (issue #112). **On by default**: unset or truthy (`1`, `true`, `yes`, case-insensitive; parsed via `get_bool_env`) maintains a host directory of **bare mirrors** (`<host>/<project>.git`; a non-default port joins the host segment, e.g. `git.example.com_8443/grp/proj.git`, so two servers sharing a hostname never share a mirror), mounts the mirrors **this launch needs** — one **read-only** bind each, at their usual path under `/clone-cache` (issue #135; see *Per-launch mirror mounts* below) — and forks a detached background **updater** (`python -m lmer_cli.clone_cache`, repo URLs delivered on stdin) that creates/refreshes the mirrors for the repos the session is about to clone (project, work, napkin/taskdef). The session never waits on maintenance: a cold cache just means a plain direct clone while the updater builds the mirror for next time (the first run therefore transfers such a repo twice — once for the workspace, once for the mirror), and a **stale mirror is never wrong** — the container clones with `--reference <mirror> --dissociate`, so it still talks to the real origin and fetches whatever the mirror lacks; origin stays the real remote (branch/MR checkout and push flows are untouched) and `--dissociate` repacks the clone so the workspace never depends on the cache afterwards. Concurrent updaters serialize per-mirror on a non-blocking `flock` (a held lock means that mirror is skipped, never queued on); mirrors are created with `gc.auto=0` so a fetch can never repack packfiles out from under a concurrently-reading container. Everything is fail-soft: a disabled cache, an unusable cache directory, an updater failure, or a failed cache-referenced clone all degrade (with a warning) to the plain direct clone lmer did before. Set `LMER_CLONE_CACHE=0` (or `false`/`no`) to disable mount and updater together. **Credentials never touch the cache or any command line**: mirrors store only the scrubbed origin URL, the tokenized URL is delivered to the updater via stdin and to git via ephemeral per-process env config (never argv), a **non-http(s)** URL — whose userinfo is a transport login rather than an HTTP credential — is fetched from a URL that keeps the `user@` an ssh remote needs and drops any password, and gets no auth header at all (issue #163), and the updater's log (`~/.lmer/logs/clone-cache.log`, size-capped, credential-scrubbed) lives outside the mounted cache root. A credentialed fetch sends **exactly one** `Authorization` header — its own: an `http.extraHeader` from your git config (or an inherited `GIT_CONFIG_KEY_n` pair) is cancelled first, where previously both went out and the remote picked between them, and `credential.helper` is reset so nothing can substitute other credentials or block the detached updater on an interactive unlock. That cancellation is deliberately blunt — an empty `http.<url>.extraHeader` resets git's *whole* header list for the URL, not just its `Authorization` entries, so a **required non-auth** header you carry via `http.extraHeader` (proxy routing, a tenant id) is dropped on a URL lmer credentials; git offers no narrower instrument, and the accumulated list cannot be read back and re-emitted selectively (`git config --get-urlmatch` reports only the single best-matching value); tracked in issue #179. **A rejected credential does not cost the mirror** (issue #157): an injected token is not necessarily one the target host accepts — with `GITLAB_TOKEN` set and no GitHub token, the generic token fallback puts that PAT into `github.com` URLs, and GitHub challenges it even for a public repo — so an attempt that carried credentials and failed is retried once with **lmer's own injection dropped and nothing else changed**, and the retry is recorded in the updater log. The retry is the tokenless environment: it undoes only what lmer attached, so your own git config — headers and credential helper included — still authenticates it, exactly as it would a fetch lmer never credentialed. Only a non-zero git exit earns that retry: a fetch that hit its timeout, or a local filesystem error, is reported as-is rather than paying for a second doomed transfer while the mirror's lock is held. A URL lmer could not credential (no token for that host) is left entirely to your own git config — credential helper included — and makes exactly one attempt; a working token still succeeds on the first. Note: bare-mirror fetches never pull git-LFS content, so warm-mirror savings don't extend to LFS objects (LFS-tracked repos still benefit for their plain git objects). The detached updater runs on the **host**, so its Python import path is deliberately not caller-controlled: it is launched with `-P` (`PYTHONSAFEPATH`, keeping the launch cwd off `sys.path`), `PYTHONPATH` pinned to lmer's own package directory, and a trusted cwd — a stray `lmer_cli/` directory in whatever directory you ran `lmer` from can never become host-side code. The updater entrypoint is also invocable standalone (URLs on stdin, one per line) by external schedulers — a systemd timer or k8s CronJob warming a shared read-only cache uses the same code. **Per-launch mirror mounts (issue #135):** the container is given **only the mirrors for the repos this launch clones** (project, work, napkin/taskdef, plus any secondary MR/PR target the container clones alongside the primary — deduplicated, since the work and napkin repo are frequently one URL), each as its own read-only bind at the same path under `/clone-cache` the whole-root mount used to give it, so the container-side lookup is unchanged. A cached repo unrelated to the session — a private repo whose credentials this session was never given — is therefore not visible in it at all. lmer previously mounted the cache *root*, which handed every session the full history of every repo you had ever cached; `:ro` protected the cache's integrity, not its confidentiality. Only mirrors that **already exist** are mounted: a repo the cache has not built yet contributes no bind (the runtime is never handed a missing source, which Podman would create as an empty directory on your host) and takes the unchanged cold-cache path — direct clone now, warm mirror next time. A mirror without a `HEAD`, or one whose path is a symlink pointing outside the cache root, is skipped for the same reason it would never be used: the container can't borrow from it, and with per-mirror binds a symlink would be followed host-side. This is a **host-side** variable read by the launching CLI; the container is steered via `LMER_CLONE_CACHE_PATH` (below).

- **`LMER_CLONE_CACHE_DIR`** - Host directory backing the persistent clone cache (see `LMER_CLONE_CACHE`). Empty or unset falls back to the default `~/.lmer/clone-cache`; a set value gets `~` expansion and must be an **absolute** path — a relative value is refused with a warning and the default is used instead, because it would otherwise split the feature in two (Podman reads `cache:/clone-cache:ro` as a *named volume* while the host-side updater populates a real `./cache` directory, so the container would never see the mirrors). An obviously-broad root (`/`, or your home directory itself) is refused the same way. Since #135 that is a **host-side** guard rather than a confidentiality one — the container never sees the root, only the individual mirrors a launch needs — but the updater still scatters `<host>/<group>/<project>.git` mirror trees directly through this directory, which your home directory (let alone `/`) should not be. A dedicated absolute directory — `~/mirrors`, `/srv/lmer-clone-cache` — is the intended shape. The directory is created on first use; if it cannot be created, lmer warns and launches without the cache mount. Safe to delete at any time to reclaim disk — thanks to `--dissociate`, existing workspaces keep working, and the updater simply re-creates the mirrors it needs (auto-gc is disabled on mirrors, so deleting the cache periodically is also the simplest way to compact accumulated packs). This is a **host-side** variable read by the launching CLI; it does not need to reach inside the container.

- **`LMER_CLONE_CACHE_PATH`** - Set **by lmer inside the container** (not a host input): the container-side root of the read-only clone-cache mounts (`/clone-cache`) whenever the cache is enabled and its host directory is usable; unset when `LMER_CLONE_CACHE=0` or the host cache directory was unusable. It is set even on a **cold** cache, where the launch mounts no mirror at all (see #135 above) — the variable advertises where mirrors would be, and the lookup below simply misses and clones directly. The container clone script (`clone_and_exec.py`) is a pure cache **consumer** keyed off this variable's presence: when a mirror for the clone URL exists it adds `--reference <mirror> --dissociate`, otherwise it clones directly — it never creates, refreshes, or writes anything in the cache.

- **`LMER_PIDS_LIMIT`** - Overrides the container PID cap that LMER passes as `--pids-limit` to `podman` (default `512`). Accepts any **positive integer**, or **`-1`** for "unlimited". Any other value — `0`, other negatives, or non-numeric — is rejected with a warning and falls back to `512`, so a misconfigured *value* can never silently weaken the fork-bomb safety bound. This is a **host-side** variable read by the launching CLI; it does not need to reach inside the container. Raise it (or set `-1`) on hosts affected by the cgroup-v1 pids-controller counter leak, where phantom fork entries accumulate over a long session and prematurely exhaust the cap — see [Troubleshooting: containers hit the PID cap](#troubleshooting-containers-hit-the-pid-cap-cgroup-v1-pids-leak). **Rootless-podman caveat:** on cgroup-v2 hosts where systemd has not delegated a controller to `user@<uid>.service` (Fedora/RHEL default delegates only a subset), the corresponding resource flag — including `--pids-limit` when the `pids` controller isn't delegated — is **dropped entirely** rather than passed (crun would otherwise abort or hang the session). lmer warns loudly and points at the fix: create `/etc/systemd/system/user@.service.d/delegate.conf` with `[Service]` / `Delegate=cpu cpuset io memory pids`, then `sudo systemctl daemon-reload`. Root podman and hosts where the user-slice controllers file is missing (e.g. cgroup v1) are not gated — they always receive the flags.

- **`LMER_CPUS`** - Overrides the container CPU quota that LMER passes as `--cpus` to `podman` (default `1`). Accepts a **positive number of cores up to 4096**, integer or fractional (`2`, `8`, `0.5`, `1.5`, at most 9 fractional digits). Any other value — `0`, negatives, `inf`/`nan`/scientific notation, non-numeric, or magnitudes past 4096 — is rejected with a warning and falls back to `1`; there is no "unlimited" spelling, so a misconfigured *value* can never silently remove the CPU bound (to use every core, name the core count). Podman still enforces its own bounds at launch. Raise it when a session's workload is CPU-bound — a parallel test suite or build is capped at a single core out of the box, however many the host has. This is a **host-side** variable read by the launching CLI; it does not need to reach inside the container, and it can be set from a preset's `env` or your `.env` exactly like `LMER_PIDS_LIMIT`. The same **rootless-podman cgroup-v2 delegation caveat** applies: when the `cpu` controller isn't delegated to `user@<uid>.service`, `--cpus` is dropped entirely rather than passed — see `LMER_PIDS_LIMIT` above for the warning and the `delegate.conf` fix.

- **`LMER_<TASK>_CPUS`** / **`LMER_<TASK>__<REPO>__CPUS`** - The same quota, scoped to one taskdef (`LMER_DEVELOP_CPUS`) or to one taskdef on one repository (`LMER_DEVELOP__AGENTS_GLOBAL__CPUS`). See **Scoped container resources** below for the ladder, the naming rules and what happens to an invalid value.

- **`LMER_MEMORY`** - Overrides the container memory cap that LMER passes as `--memory` to `podman` (default `2g`). Accepts an **integer with an optional unit suffix, resolving to at least `6m`** — `b`, `k`, `m`, `g` or their two-letter forms (`kb`, `mb`, `gb`), case-insensitive, bytes when omitted (`8g`, `512m`, `2G`, `1073741824`); spellings outside that subset (fractions like `2.5g`, `t` suffixes) also fall back. Any other value — including sizes below the floor, like a bare `8` meaning eight bytes, which would otherwise abort the launch — is rejected with a warning and falls back to `2g`, so — as with `LMER_CPUS` — a misconfigured *value* can never silently remove the memory bound. This is a **host-side** variable read by the launching CLI; it does not need to reach inside the container, and it can be set from a preset's `env` or your `.env`. The **rootless-podman cgroup-v2 delegation caveat** described under `LMER_PIDS_LIMIT` applies to the `memory` controller in the same way.

- **`LMER_<TASK>_MEMORY`** / **`LMER_<TASK>__<REPO>__MEMORY`** - The same cap, scoped to one taskdef (`LMER_DEVELOP_MEMORY`) or to one taskdef on one repository (`LMER_DEVELOP__AGENTS_GLOBAL__MEMORY`). See **Scoped container resources** below.

- **`LMER_TMPFS_TMP`** / **`LMER_<TASK>_TMPFS_TMP`** / **`LMER_<TASK>__<REPO>__TMPFS_TMP`** - Controls whether the container's `/tmp` is mounted as a RAM-backed `tmpfs` (default enabled: `1` whenever `--memory` is active; **automatically skipped by default when `--memory` is not passed**, e.g. on rootless hosts without cgroup v2 `memory` controller delegation, so an uncapped container cannot pin arbitrary host RAM in `/tmp`). Accepted values: `1`/`true`/`yes` or `0`/`false`/`no` (case-insensitive). Explicitly setting `LMER_TMPFS_TMP=1` (or `LMER_TMPFS_TMP_SIZE`) mounts `/tmp` even when `--memory` is absent, and the launch message notes `, uncapped by --memory`. Keeping `/tmp` in memory avoids overlay/XFS `fsync` stalls during `pytest` (`tmp_path`), builds, and temp-file churn. The mount sets `rw,exec,nosuid,nodev,mode=1777` (keeping `/tmp` executable for test scripts and hooks, and sticky-bit world-writable for the non-root container user) and is skipped automatically if `--mount-dir`/`--mount-file` (`LMER_MOUNT_DIRS`/`LMER_MOUNT_FILES`) explicitly targets `/tmp`. Set to `0` to fall back to container overlay storage for `/tmp`. Because `tmpfs` pages count against the container's `--memory` cgroup limit (or host/user-slice RAM when uncapped), watch `LMER_MEMORY` on memory-tight workloads. Read host-side only; supports scoped tiers under **Scoped container resources** below.

- **`LMER_TMPFS_TMP_SIZE`** / **`LMER_<TASK>_TMPFS_TMP_SIZE`** / **`LMER_<TASK>__<REPO>__TMPFS_TMP_SIZE`** - Size cap passed as `size=...` on the `/tmp` `tmpfs` mount (default: **50% of the resolved container `--memory`**, e.g. `1g` at the default `2g`, `3g` when `--memory 6g`). Accepts integer sizes with optional `b`/`k`/`m`/`g`/`kb`/`mb`/`gb` suffix (case-insensitive) of at least `1m`; invalid values warn and fall through to the next tier / 50% default. Ignored when `LMER_TMPFS_TMP` resolves to `0`. Setting an explicit size also opts in when `--memory` is inactive (logged as `, uncapped by --memory`). When `--memory` is active and `LMER_TMPFS_TMP_SIZE` exceeds `--memory`, lmer emits a warning because filling `/tmp` will hit the container cgroup limit first. Read host-side only; supports scoped tiers under **Scoped container resources** below.

- **`LMER_GPU`** - Opts a session into NVIDIA GPU access; unset or blank keeps today's GPU-free behavior. Accepts `all` or a comma-separated list of decimal device indexes (`0`, `0,1`). Other values warn and fall through the scoped ladder below; if no valid value answers, GPU access stays disabled. Podman receives CDI selectors such as `--device nvidia.com/gpu=all` or `--device nvidia.com/gpu=0`. Before adding those arguments, lmer reads `podman info --format json`. Whenever `host.discoveredDevices` is present it decides: it must hold a `source: cdi` record with an `nvidia.com/gpu` id. Podman 6.0 and newer leave the key out when they found no devices, so on those releases (told apart by `version.Version`, or by `host.cdiSpecDirs`, which only 6.0+ prints) an absent key means no GPU. Podman before 6.0 never reports devices, so for a **local** engine (`host.serviceIsRemote` is `false`) lmer reads `/etc/cdi` and `/var/run/cdi` on the machine it runs on and accepts a spec file the way CDI loads one: an exact, case-sensitive `.json` or `.yaml` suffix (not `.yml`), `kind: nvidia.com/gpu`, and at least one device with a `name` and non-empty `containerEdits`. This fallback does not read `cdi_spec_dirs` from containers.conf. Before Podman 5.5, `podman run` ignores that setting too and always loads both directories, so the scan matches Podman exactly. From 5.5 on, `podman run` honours `cdi_spec_dirs`, and Podman 5.5.x (containers/common v0.63) defaults it to `/etc/cdi` only. On 5.5.x, a spec found only in `/var/run/cdi`, where NVIDIA's `nvidia-cdi-refresh` service writes it by default, is not loaded. Such a host gets a grant that fails at container start. From 5.5 on, the same happens whenever `cdi_spec_dirs` is set to leave out the directory that holds the spec. A remote engine (`podman-remote`, `CONTAINER_HOST`, a named connection, and therefore sessions the platform container launches) is never scanned, because its spec directories are not on this machine: before Podman 6.0 it warns and launches without GPU access. An unreadable Podman version, and missing, unreadable, or malformed support metadata, behave the same way and warn with the setup action. When metadata reports support but the GPU-enabled runtime invocation is rejected at container start, lmer returns that failure and does **not** retry without the requested GPU. The host needs an NVIDIA driver and [NVIDIA Container Toolkit](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/install-guide.html); [generate/refresh the NVIDIA CDI specification](https://docs.nvidia.com/datacenter/cloud-native/container-toolkit/latest/cdi-support.html) for Podman. Rootless Podman also needs permission to access the injected device nodes; CDI improves rootless compatibility but does not grant missing host permissions. Drivers, CUDA software in the session image, and GPU scheduling are not installed or managed by lmer.

- **`LMER_<TASK>_GPU`** / **`LMER_<TASK>__<REPO>__GPU`** - The same opt-in grant, scoped to one taskdef (`LMER_DEVELOP_GPU`) or to one taskdef on one repository (`LMER_DEVELOP__AGENTS_GLOBAL__GPU`).

- **`LMER_GPU_GRANTED`** - Set **by lmer inside the session container** to the accepted request (`all`, `0`, `0,1`) only when runtime metadata supported it and GPU arguments were added. Unset means the launch has no GPU grant. A host, preset, or `.env` value cannot forge this marker.

#### Scoped container resources

`LMER_MEMORY`, `LMER_CPUS`, `LMER_GPU`, `LMER_GATE_CI_BASELINE`, `LMER_TMPFS_TMP` and `LMER_TMPFS_TMP_SIZE` each answer to three variables, read **most specific first**:

1. `LMER_<TASK>__<REPO>__<KNOB>` — one taskdef on one repository, e.g. `LMER_DEVELOP__AGENTS_GLOBAL__MEMORY`
2. `LMER_<TASK>_<KNOB>` — one taskdef, any repository, e.g. `LMER_DEVELOP_MEMORY`
3. `LMER_<KNOB>` — every session, e.g. `LMER_MEMORY`

and fall back to the built-in behavior (`2g`, `1`, no GPU, CI baseline reuse off, `/tmp` tmpfs enabled at 50% of container memory) when none is set. `<KNOB>` is `MEMORY`, `CPUS`, `GPU`, `GATE_CI_BASELINE`, `TMPFS_TMP`, or `TMPFS_TMP_SIZE`; `LMER_PIDS_LIMIT` deliberately has **no** scoped spelling.

**Specificity decides, not where the value came from.** Exported variables, `.env` files (cwd, `~/.lmer/.env`, `--env-file`) and the selected preset's `env` are all merged before the limits are resolved, so a general `LMER_MEMORY` never masks a taskdef's own value whichever of them supplied it. That is the point of the feature: an explicit `--preset` replaces the preset a `LMER_<TASK>_PRESET` would have chosen, so resource policy pinned in a preset is lost the moment somebody selects a model — pinned in these variables it is not.

**`<TASK>`** is the taskdef id and **`<REPO>`** the repository's project path with the host dropped, both uppercased with every character outside `[A-Za-z0-9]` turned into `_`: taskdef `code-review` → `CODE_REVIEW`, repo `agents/global` → `AGENTS_GLOBAL`, repo `group/sub/project` → `GROUP_SUB_PROJECT`. The mapping is therefore many-to-one (`code-review` and `code_review` derive the same name), and an id with no ASCII alphanumerics derives no scoped name at all — the generic variable still applies. A session with no repository has no repo tier and falls back to the taskdef one — `--no-repo` and the platform's assistant, `--no-clone`, and a `--checkout` run whose repo URL could not be resolved (a non-fatal warning). `--no-task` has neither tier: it selects no taskdef, so only `LMER_MEMORY` / `LMER_CPUS` / `LMER_GPU` apply to it, exactly as `--preset`/`LMER_PRESET` are the only preset selectors there. There is no repo-only tier.

**Blank and invalid values.** A blank or whitespace-only value reads as unset and falls through to the next candidate. An invalid one — anything the grammars above reject — warns and also falls through to the **next candidate**, not straight to the default: with `LMER_DEVELOP_MEMORY=lots` and `LMER_MEMORY=4g` the session gets `4g`; with an invalid GPU value and no broader valid one, GPU access stays off. Only when nothing in the ladder answers does the built-in behavior apply, so no combination of settings can leave a CPU or memory bound unset, grant an invalid GPU request, or stop a session launching.

**Sessions the platform spawns.** When `lmer platform` runs in a container (`lmer platform --container`), the `lmer` that resolves this ladder is the one *inside* that container, so a variable exported on the host only counts if it is forwarded in. The launcher forwards host environment by allowlist, and `LMER_MEMORY`, `LMER_CPUS`, `LMER_GPU`, `LMER_GATE_CI_BASELINE` and every scoped spelling are matched as patterns (`LMER_*_MEMORY` / `LMER_*_CPUS` / `LMER_*_GPU` / `LMER_*_GATE_CI_BASELINE`) — they carry a taskdef id and a project path, so they cannot be enumerated, the same reason `GITLAB_TOKEN_*` is a prefix there. `~/.lmer/.env` is the equivalent and works without any forwarding: the daemon loads it and it rides the state mount. `--env NAME` on `lmer platform --container` forwards one more by hand.

These are **host-side** variables read by the launching CLI. They do not need to reach inside the *session* container. The CI-baseline toggle is the one exception: its *resolved* value is passed in as `LMER_GATE_CI_BASELINE`. `lmer --show-env` lists them with their sources like any other `LMER_*` variable, and a `--verbose` launch prints the resources it resolved and what set each one (`📐 Limits: cpus=2 (LMER_CPUS), memory=4g (LMER_DEVELOP_MEMORY), pids-limit=512 (default), gpu=0 (LMER_DEVELOP_GPU), gate-ci-baseline=on (LMER_DEVELOP__AGENTS_GLOBAL__GATE_CI_BASELINE)`) — verbose-only, like the `🎛️  Preset:` and `🤖 Harness:` lines beside it. A disabled or unsupported GPU appears as `gpu=none` with its source. A flag the rootless-podman delegation caveat or GPU metadata check dropped appears in neither the container arguments nor `LMER_GPU_GRANTED`, because both surfaces come from one resolution. Changing any of them affects the next launch; nothing resizes a container that is already running.

- **`LMER_PORT_COUNT`** - Number of host ports to allocate from the pool (see `LMER_PORT_POOL`) and publish into the container, so a service Claude starts inside (e.g. a dev web server) is reachable from the host. Equivalent to the `--ports` flag, which takes precedence when both are set. Must be a non-negative integer; `0` (or unset) disables port passthrough. A non-numeric value aborts startup with an error. The allocated ports are exported to the container as `LMER_PORTS`. Read by the host CLI only.

- **`LMER_PORT_POOL`** - Inclusive port range `LOW-HIGH` the `--ports`/`LMER_PORT_COUNT` ports are picked from (default `8800-8899`, kept distinct from the FastAPI range `8700-8799` so both features can be used together). Equivalent to the `--port-pool` flag, which takes precedence. The host CLI picks the requested number of currently-free ports from this pool before the container starts, so multiple `lmer` instances on the same host get disjoint ports without manual coordination. If fewer than the requested number of free ports are available, startup aborts with an error. Read by the host CLI only.

- **`LMER_PORTS`** - Set **by lmer inside the container** (not a host input): a comma-separated list of the ports allocated via `--ports`/`LMER_PORT_COUNT` (e.g. `8842,8857`). Each is published on the host (loopback `127.0.0.1` by default, overridable via `LMER_PORT_BIND`) with the same port number inside and out. Services Claude starts should bind to `0.0.0.0` on one of these ports to be reachable from the host. Empty/unset when no ports were requested.

- **`LMER_PORT_BIND`** - Host bind address used when publishing `--ports`/`LMER_PORT_COUNT` mappings (default `127.0.0.1`). Equivalent to the `--port-bind` flag, which takes precedence when both are set. Set to `0.0.0.0` to expose the allocated ports on every host interface (so other machines on the LAN can reach a service Claude starts inside the container), or to a specific IP (e.g. `192.168.1.42`) to publish only on that interface. The value is also used to probe for free ports in the pool, so the chosen ports are guaranteed bindable on that address. **Security note:** the default is loopback for a reason — opening published ports to the network exposes any service Claude binds inside the container; only widen the bind when you trust both the network and what the agent is running. Read by the host CLI only.

Codex uses native startup and structured delivery. The PTY timing settings
`LMER_AUTO_START_DELAY`, `LMER_AUTO_START_READY_TIMEOUT`,
`LMER_AUTO_START_READY_MARKER`, `LMER_AUTO_START_NUDGE_DELAY`,
`LMER_AUTO_START_SETTLE_DELAY`, `LMER_START_PROMPT_DELAY` and
`LMER_SUBMIT_ENTER_DELAY` do not apply to Codex.
`LMER_START_PROMPT` still submits after startup acceptance, and may steer the
active turn. See [Codex delivery](CODEX-DELIVERY.md).

- **`LMER_CODEX_RPC_TIMEOUT`** - Seconds one Codex app-server request may take before the delivery adapter treats it as failed (default `10`; a float in `(0, 600]`, anything else falls back to the default with a warning). A timeout never causes a resend. The effective value (`rpc_timeout`) and observed RPC latency (`rpc_latency`: count, max, p99 and timeouts over the last 200 calls) appear in `/healthz` under `codex_delivery`. Read by `lmer-supervisor` for Codex sessions and forwarded into the container by the host CLI; the platform daemon sizes its submitting `POST /input` read timeout from the session's reported value (`5 + 7 × deadline` seconds), falling back to its own environment for a session that does not report one.

- **`LMER_AUTO_START_DELAY`** - Seconds the supervisor waits before injecting the initial `/start` into Claude (the marker-based prompt-ready wait, see `LMER_AUTO_START_READY_TIMEOUT`, may extend this). Accepts a float (default `1.5`); negative values are clamped to `0`. Also settable per-invocation with `--auto-start-delay`. Has no effect under `--manual-start`/`LMER_MANUAL_START`. Parsed by `lmer-supervisor` and forwarded into the container by the host CLI.

- **`LMER_AUTO_START_NUDGE_DELAY`** - Seconds between the follow-up carriage-return "nudges" that the supervisor sends after auto-injecting `/start`. The initial Enter is occasionally swallowed during Claude's startup re-render, leaving `/start` typed but unsubmitted; the supervisor sends a few bare CRs afterward to re-trigger submission (each is a harmless no-op once `/start` has gone through). Accepts a float (default `0.5`); negative values are clamped to `0`. Has no effect under `--manual-start`/`LMER_MANUAL_START`. Parsed by `lmer-supervisor` and forwarded into the container by the host CLI.

- **`LMER_AUTO_START_READY_TIMEOUT`** - Maximum seconds the supervisor will wait for Claude's input-prompt glyph (`❯`) to appear in the output stream before auto-injecting `/start`. Claude Code v2.1.119 changed Enter routing so any modal/dialog open during startup (theme picker, IDE detect, permission prompt, etc.) consumes a CR rather than also submitting input-box text; waiting for the prompt glyph lets Claude finish its startup chain before we type. On timeout the injection fires anyway (with the cooked-mode pre-clear + CR nudges still providing best-effort delivery). Accepts a float (default `15.0`); set to `0` to disable marker-based readiness and inject purely on the initial delay. Has no effect under `--manual-start`/`LMER_MANUAL_START`. Parsed by `lmer-supervisor` and forwarded into the container by the host CLI.

- **`LMER_AUTO_START_READY_MARKER`** - UTF-8 string the supervisor scans for in Claude's output to decide that the input prompt has rendered (default `❯` — U+276F). The marker is a heuristic: `❯` is also used as a row-selection indicator in some TUI pickers, so a future Claude UI change could shift the right marker. Override here lets you patch in a more specific string (e.g. a unique-to-input-box sequence) without an lmer release. Set to the empty string to disable marker gating entirely (equivalent to `LMER_AUTO_START_READY_TIMEOUT=0`). Has no effect under `--manual-start`/`LMER_MANUAL_START`. Forwarded into the container by the host CLI.

- **`LMER_AUTO_START_SETTLE_DELAY`** - Seconds the supervisor pauses after the ready marker is observed before typing the start command. The prompt glyph often renders mid-way through a multi-screen redraw; the short settle lets the input box reach its steady, focused state so the injected text isn't dropped. Accepts a float (default `0.25`). Has no effect under `--manual-start`/`LMER_MANUAL_START`. Parsed by `lmer-supervisor` and forwarded into the container by the host CLI.

- **`LMER_START_COMMAND`** - Text the supervisor types (followed by Enter) to begin the task once the TUI is ready. The default comes from the active harness's supervisor profile — claude uses its native `/start` slash command, the other harnesses get a generic start instruction (see the profile table in [HARNESSES.md](./HARNESSES.md)). Override to patch a harness TUI change without an lmer release. Has no effect under `--manual-start`/`LMER_MANUAL_START`. Read by `lmer-supervisor` and forwarded into the container by the host CLI.

- **`LMER_QUIT_SEQUENCE`** - Key/text steps the supervisor types to make the wrapped TUI exit during a self-shutdown (SIGUSR1). Steps are separated by `|` and unicode-escape decoded — e.g. `\x03|\x03` for Ctrl-C twice, `/quit\r` for a typed command plus Enter. An empty value disables the chord step entirely, so shutdown escalates straight to SIGTERM. The default comes from the active harness's supervisor profile (see the profile table in [HARNESSES.md](./HARNESSES.md)). Read by `lmer-supervisor` and forwarded into the container by the host CLI.

- **`LMER_WINSIZE_RECHECK_DELAY`** - Seconds after launch when the supervisor re-queries the host TTY size and re-applies it to the wrapped PTY (delivering a SIGWINCH). Covers terminals — notably VSCode's integrated terminal — that haven't propagated their real size by the moment the container TTY is allocated, which otherwise leaves the TUI laid out for a stale 80x24-ish default until a manual resize. Accepts a float (default `0.5`). Parsed by `lmer-supervisor` and forwarded into the container by the host CLI.

- **`LMER_START_PROMPT`** - Follow-up prompt the supervisor types and submits a short, configurable delay after auto-injecting `/start` (see `LMER_START_PROMPT_DELAY`), so an automated run can hand Claude an extra instruction without manual typing (e.g. `"make sure to research X online first"`). Claude queues input typed while it is still working on `/start`, so the prompt becomes the next conversation turn. Its submit Enter gets the same bare-CR nudge re-submission as `/start` (governed by `LMER_AUTO_START_NUDGE_DELAY`) in case the initial CR is swallowed. Set on the host via the `--prompt` CLI flag (which populates this var); an empty or unset value means no follow-up. Tied to auto-start, so it is a **no-op under `--manual-start`/`LMER_MANUAL_START`** (nothing is auto-injected then). Forwarded into the container by the host CLI.

- **`LMER_START_PROMPT_DELAY`** - Seconds the supervisor waits between submitting the auto-`/start` and injecting the follow-up `LMER_START_PROMPT`. The delay lets `/start` register as a slash command first; without it, on a slow system the prompt text is typed before `/start` has been recognized and both land on the same input line (`/start <prompt text>`) instead of as separate turns. Accepts a float (default `2.0`); negative values are clamped to `0`. Has no effect when no follow-up prompt is set, and (like the prompt itself) is a no-op under `--manual-start`/`LMER_MANUAL_START`. Also settable per-invocation on the supervisor with `--start-prompt-delay`. Parsed by `lmer-supervisor` and forwarded into the container by the host CLI.

- **`LMER_SUBMIT_ENTER_DELAY`** - Seconds the supervisor waits between typing a submitted message and pressing Enter on it (`POST /input` with `append_newline`, which is every message the platform chat pane, `lmer pipe`, `lmer platform ctl input` and the Slack path send). It is the margin *on top of* waiting for the harness to read the text — see the `POST /input` contract below — covering a harness that may still be coalescing input in its own event loop after the read. Accepts a float from `0` to `1.0`; `0` is honored, and anything else — non-numeric, negative, non-finite (`nan`, `inf`, `1e400`), or above the ceiling — warns on stderr and falls back to the default `0.2`. The ceiling is not a preference: the wait runs while the PTY write lock is held, so a large value freezes the session's terminal I/O for its duration, and the obvious slip here is milliseconds-for-seconds (`LMER_SUBMIT_ENTER_DELAY=200` is rejected, not honored). Raise it if long messages still land typed-but-unsubmitted, but note two limits it does not lift: a message with **many embedded newlines** does not submit under any delivery variant tried (issue #230), and on a **heavily loaded host** a send can still land unsent, where raising the delay to `1.0` was measured *not* to help (issue #231). Read at each send by `lmer-supervisor` but sourced from the container's environment, which is fixed when the session is created — so **changing it on the host affects sessions started afterwards, not the one you are looking at**; restart the session to retune it. Forwarded into the container by the host CLI.

- **`LMER_ANSWER`** - Answer to the run's recorded open question (the durable `open_question` field a previous session stored via `work state set --stop-reason=question --question "<text>"`). **Flag-only**: sourced exclusively from the `--answer` CLI flag (which populates this var, same deliberate pattern as `LMER_START_PROMPT`); a host-exported or `.env`-set `LMER_ANSWER` is never forwarded. An answer is one-shot data while `.env` is standing configuration — an env fallback would let a stale value silently auto-answer every future question-stop on the project. (A future Track-B remote-delivery leg may add a consume-once delivery channel.) At session start, `work session-start` applies it automatically when the resolved run is actually stopped on a recorded question: it appends a `question_answered` event carrying both texts (secret-redacted), clears the question stop, and prints a resume brief that leads with the question+answer pair — so a fresh session resumes with clean context instead of reviving the session that asked. When the run has no open question the value is ignored (fail-soft). See docs/RUN-STATE.md §2.

- **`LMER_RUN_NAME`** - The run's kebab-case name, recorded at session start. **Flag-only**: sourced exclusively from `lmer --name <kebab>`; a host-exported or `.env`-set `LMER_RUN_NAME` is never forwarded (the `LMER_ANSWER` rule — a name is one-shot launch data, and a stale export would name every future run on the project). Applied **once**, by `work session-start`, on the call that opens the record's session, through the same rules as `work name` (normalised to kebab-case; names are unique per project): a name another run holds, or one nothing survives of after normalisation, is a one-line stdout warning and the run stays unnamed — a cosmetic label never refuses a session, and neither does any failure applying it. Stripped from every spawn-harness child (a child's record is its own, not the parent's). See docs/RUN-STATE.md §4.

- **`LMER_RUN_GOAL`** - The run's goal, recorded at session start. **Flag-only**, from `lmer --goal "<text>"`, with the same never-forwarded rule as `LMER_RUN_NAME`. Applied once by `work session-start` on the session-opening call (`goal_set` event, secret-redacted); an explicit launch goal replaces a goal inherited from a continuation source. A multi-line goal reaches the container like any other multi-line value (the `-e NAME` marker leg). Stripped from every spawn-harness child.

- **`LMER_LAUNCH_UID`** - A pre-minted execution uid (32 lowercase hex) this launch records under on a schema-2 work repo; the platform mints one for every schema-2 spawn, resume and answer so it can key the run `host/project/<uid>` before the container starts. **Flag-only**: sourced exclusively from `lmer --launch-uid <uid>`; a host-exported or `.env`-set `LMER_LAUNCH_UID` is never forwarded (a stale exported uid would make every launch reuse one record's identity). In the container, before the session uid is minted, a uid that already names a record in the project's run area refuses the session start (exit 2, `Session start refused: launch uid already names a record`). A launch with no repository (a repo-less thread chat, or `LMER_NO_REPO`) has no run area, so there is nothing for its uid to collide with and the check passes; a run area that exists but cannot be listed refuses the start (exit 2), since "no record" is only an answer once the area was read. Otherwise the uid becomes `LMER_SESSION_ID` and is removed from the environment (one-shot), so a child session mints its own. A value that is not 32 lowercase hex is ignored there and a fresh uid minted. On a schema-1 tree it is dropped unread.

- **`LMER_TASK_TARGET`** - The primary task target as the container reads it. A work-item, reference or `other` URL is exported as given; a repository target — a local filesystem path (`lmer chat .`, `./`, `../x`, an absolute checkout path) or a bare repository URL — and no target at all export **empty**. A repository carries no identity worth a slug, so the empty target makes every slug derivation yield the bare taskdef (`chat`, not `chat-.`); it is delivered empty rather than left absent so the container can never fall back to a value from its own environment. The platform resumes and answers a schema-2 record with an empty recorded target by its uid, naming the repository with `--repo` (the request's `repo_url` or the run's recorded clone URL); a schema-1 record with an empty target is still refused there. Groups created before this rule (`chat-.`) stay addressable by their recorded slug. See docs/RUN-STATE.md §3.

- **`LMER_SESSION_ID`** - Which work-repo record this launch writes in: in a schema-form work repo every launch owns `<project>/_runs/<slug>/<session-id>[--<name>]/`, and this variable is what picks one ([RUN-STATE.md §5](./RUN-STATE.md), [SCHEMA.md](./SCHEMA.md)). It is normally **minted inside the container** at startup — `clone_and_exec.main`, before anything is placed, as UTC timestamp + pid + random — and inherited unchanged by the runner, the hooks and every `work` invocation, so an ordinary launch opens a record of its own. As a *host* input it is **flag-only**: sourced exclusively from `lmer --session <id>`, never from a host-exported or `.env` `LMER_SESSION_ID`. That refusal is stricter in kind than `LMER_ANSWER`'s, not merely the same habit: **every** lmer container exports this variable, so an agent that runs `lmer` to spawn a child session always has one in its own environment — an env fallback would send the child into its parent's record and leave two live containers writing one `state.yaml`, which is the collision the per-launch record exists to prevent. Injecting it is how a resume continues the record it resolved instead of opening a fresh one beside it (see `--session` below). It also names the session in `owner` claims and in every recorded event, and is `unknown` when unset.

- **`SLACK_BOT_TOKEN`** - Slack Bot User OAuth Token (`xoxb-...`) used by the Slack-thread chat integration. **Required** whenever a Slack thread permalink is passed as a target to `lmer chat` — lmer fails fast at startup if it is missing. Typically set in your `.env` file. Forwarded into the container, where the `lmer-slack` CLI uses it (Bearer auth) for all Slack Web API calls. See [Slack Thread Chat](#slack-thread-chat) for how to create the Slack app and obtain the token.

- **`SLACK_APP_TOKEN`** - Slack App-Level Token (`xapp-...`, scope `connections:write`). Required by the platform daemon's Slack assistant ingress and the legacy `lmer-slack-listener` for Socket Mode. It is also forwarded into the container when set alongside a Slack target, but the in-container thread-chat flow consumes only `SLACK_BOT_TOKEN`. See [platform ingress setup](PLATFORM-QUICKSTART.md#assistant-mentions-and-dm-replies).

- **`LMER_SLACK_CHAT_IDLE_TIMEOUT_MINUTES`** - Read **host-side by `lmer-slack-listener`**: minutes without thread messages or new session bus activity (including quiet notes) before a spawned session is disconnected and a reconnect hint is posted (default `300`, i.e. 5 hours). Invalid values fall back to the default.

- **`LMER_SLACK_CHAT_MAX_SESSIONS`** - Read **host-side by `lmer-slack-listener`**: maximum number of concurrently running `lmer chat` sessions (default `5`). When the limit is reached the listener replies that all session slots are busy instead of spawning another.

- **`LMER_SLACK_CHAT_BIN`** - Read **host-side by `lmer-slack-listener`**: the executable used to spawn sessions (default `lmer`). Set this to an absolute path when `lmer` is not on the listener process's `PATH`.

- **`LMER_SLACK_CHAT_CWD`** - Read **host-side by `lmer-slack-listener`**: working directory for spawned `lmer chat` processes (default `/tmp/lmer-slack-chat-sessions`). Must **not** be a git checkout — lmer would infer a repo target from it, but chat sessions start repo-less so the agent can resolve and clone a workspace from the conversation.

- **`LMER_SLACK_CHAT_LOG_DIR`** - Read **host-side by `lmer-slack-listener`**: directory for per-session PTY transcripts, one file per `(channel, thread_ts)` (default `/tmp/lmer-slack-chat-sessions/logs`).

- **`LMER_SLACK_CHAT_ENV_FILE`** - Read **host-side by `lmer-slack-listener`**: path to a `.env` file forwarded to each spawned `lmer chat` as `lmer --env-file <path>`. The listener spawns sessions from a scratch working directory with no `.env` of its own, so variables that live only in its deployment `.env` (git tokens like `GITLAB_TOKEN_<host>`, `LMER_*` settings, ...) would otherwise be dropped at the container boundary (issue #75); pointing this at that `.env` carries them into the chat container. Overridden by the `--lmer-env-file` flag; unset (and no flag) means no `--env-file` is passed and spawning is unchanged.

- **`LMER_SLACK_DM_ALLOWED_USERS`** - Read **host-side** by `lmer-slack-listener`, assistant mention routing and `lmer-signal dm`: comma-separated Slack user IDs or handles allowed to DM the listener, invoke the assistant through a top-level or threaded mention, reply under an assistant DM parent, and receive a one-shot DM from a run. **Unset or empty means nobody** for all of those routes: the listener or assistant route silently refuses inbound messages and logs a refusal naming this variable; outbound DMs are refused on stderr naming it, with no public-thread fallback or prompt. Disabled-mode legacy channel mentions retain their existing listener behavior. An entry matching `^[UW][A-Z0-9]{8,}$` exactly is an ID matched case-sensitively only to the user's ID; every other entry is a handle matched case-insensitively, with a leading `@` dropped, only to Slack's confirmed handle. Only the user ID and the handle Slack holds are compared, never a self-set display name; an inbound handle entry needs `users:read` so the listener can look up the sender's handle from their ID. A person whose conversation this session is already connected to is reachable regardless — but only where the operator, the launch or the platform made that connection, never where the run made it itself. The Slack app must carry **`im:write`** for `lmer-signal dm` to work at all. Naming an outbound recipient by handle also needs `users:read`; without it only user IDs resolve, so list IDs unless the app has that scope. This list stays on the host and is never passed through the container environment. **Once the operator saves the first grant** (projects mode only), assistant mention routing no longer reads this list: grants decide mentions, and the list keeps deciding replies under assistant DM parents and `lmer-signal dm`. See [PEOPLE-AND-GRANTS.md](./PEOPLE-AND-GRANTS.md).

  **Upgrade note:** inbound Slack DMs were previously open when this list was unset. After upgrading, set `LMER_SLACK_DM_ALLOWED_USERS` to the permitted user IDs or handles before expecting the listener to accept DMs.
- **`LMER_SLACK_LOG_LEVEL`** - Read **host-side by `lmer-slack-listener`**: Python logging level for the listener (default `INFO`). Overridden by the `--log-level` flag.

- **`LMER_PRESETS_FILE`** - Read **host-side** (by `lmer-slack-listener` and the `lmer` CLI): path to a JSON file of named startup presets — operator-defined bundles of `checkout`/`service`/`env`/`args` selectable with a `$preset:<name>` token in a Slack triggering message or with `lmer --preset <name>` / `LMER_PRESET` on a direct CLI invocation. Unset (the default) disables the feature. File format, field reference, validation rules, trust model, and per-consumer merge semantics: [docs/PRESETS.md](./PRESETS.md).

- **`LMER_PRESET`** - Read **host-side by the `lmer` CLI**: name of a preset from `LMER_PRESETS_FILE` to apply to the invocation, e.g. `LMER_PRESET=my-preset lmer develop <url>`. The `--preset` flag wins over it (matching `--harness`/`LMER_HARNESS`). Also honored from `.env` files (cwd, `~/.lmer/.env`, `--env-file`), so a project directory can pin a default preset. The explicit invocation always wins over the preset, and an unknown name fails fast (exit 2) listing the available presets; a blank value counts as unset (a whitespace-only value used to fail fast — as of #140 it is treated like the empty value, which already meant "no preset"). Never needs to reach inside the container — the preset's *effects* (flags, forwarded env vars) do instead. See [Startup presets](#startup-presets---preset--lmer_preset) and [docs/PRESETS.md](./PRESETS.md).

- **`LMER_SESSION_PRESET`** - Internal launch metadata: the CLI sets this to the resolved preset name and forwards it into the container for supervisor health and Slack and matrix attachment notices. It is cleared when no preset is selected; an inherited value never selects or labels a session. Use `--preset` or the preset selector variables to choose a preset. The notice's model comes from the resolved `LMER_LLM_NAME`; an unset model means the harness default.

- **`LMER_<TASK>_PRESET`** - Read **host-side by the `lmer` CLI**: the taskdef-scoped form of `LMER_PRESET` (issue #140) — it selects a preset for that one taskdef, e.g. `LMER_REVIEW_PRESET=sol-review` applies to `lmer review <mr-url>` and to no other task. The var name is derived from the taskdef id: uppercased, with every non-alphanumeric character folded to an underscore (`review` → `LMER_REVIEW_PRESET`, `code-review` → `LMER_CODE_REVIEW_PRESET`), which covers work-repo and `LMER_TASKDEF_PATHS` taskdefs as well as the built-in ones. Selection order is `--preset` > `LMER_<TASK>_PRESET` > `LMER_PRESET` — the flag always wins, and the taskdef-scoped var beats the generic one because it is the more specific selector, so `~/.lmer/.env` can pair a global default with per-task overrides. **The order is by specificity, not by source tier**: a `.env`-sourced scoped var outranks even an exported `LMER_PRESET` (deliberate — a per-task default an unrelated export could silently disable would be useless — and the only place lmer resolves file-versus-export in the file's favor, so that specific combination prints a warning naming both sides; `--preset` is the per-invocation override). Also honored from `.env` files, and applied with the same defaults-only merge semantics and guard rails as `LMER_PRESET`: an unknown name fails fast (exit 2) listing the available presets, with the selecting variable named in the error (a `--verbose` run also names it in the `🎛️  Preset:` line) so a stale value in a `.env` file is traceable. A blank value counts as unset and falls through to `LMER_PRESET`. The derivation is many-to-one (`code-review`, `code_review` and `code.review` share one variable) and an id with no ASCII alphanumerics has no scoped variable at all — see [docs/PRESETS.md](./PRESETS.md#per-taskdef-presets-lmer_task_preset). A `--no-task` invocation has no taskdef id, so only `--preset`/`LMER_PRESET` apply to it. Never needs to reach inside the container. **One instance also reaches the Slack listener:** `LMER_CHAT_PRESET` in the listener's environment applies to every session it spawns, since each is an `lmer chat` invocation inheriting that environment — a supported listener-wide default that a `$preset:` token displaces whole (see [The listener-wide default](./PRESETS.md#the-listener-wide-default-lmer_chat_preset)). See [Startup presets](#startup-presets---preset--lmer_preset) and [docs/PRESETS.md](./PRESETS.md).

- **`LMER_AGENTS`** - Read **host-side by the `lmer` CLI**: comma-delimited preset names the session's agent may fan a task out to via the in-container `spawn-harness` tool (issue #130), e.g. `LMER_AGENTS=sol-review,opus-review lmer review <mr-url>`. The `--agents` flag wins over it (matching `--preset`/`LMER_PRESET`); also honored from `.env` files and from a preset's own `env`. Each name is resolved against `LMER_PRESETS_FILE` **before the container starts** — a name matching no preset falls back to the model route when its model family implies a harness (`fable` → claude, like `LMER_LLM_NAME` autoselection), a name that is neither fails fast (exit 2), an unknown harness fails fast too, a duplicate warns and keeps the first occurrence, `--harness`/`--prompt` in the preset's `args` fold into the child config (harness into the env overlay, prompt as a preamble), and the remaining launch-shaping preset config (`checkout`/`service`, other args) is ignored with a warning (children are subprocesses of the session container, not new sessions). Credential files of every implied child harness are mounted alongside the session harness's, so a child routed to a different harness can authenticate (e.g. `~/.codex/auth.json` for a codex-routed child of a claude session); an implied child harness with no mountable credential file on the host produces a launch-time warning, never an error (#131). The resolved names cross into the container under a **different** name, `LMER_SPAWN_AGENTS` (issue #283) — this variable is a host input only, and is not set inside the container. See [Fan-out agents in docs/PRESETS.md](./PRESETS.md#fan-out-agents---agents--lmer_agents).

- **`LMER_SPAWN_AGENTS`** / **`LMER_SPAWN_AGENTS_CONFIG`** - Set **by lmer inside the container** (never host inputs, and read by nothing host-side): the resolved `--agents`/`LMER_AGENTS` selection as it reaches the session — the names comma-delimited, and a JSON object `{"<name>": {"env": {...}, "prompt": "..."?}}` carrying each preset's env overlay plus an optional prompt preamble folded from its `args`. Consumed by `spawn-harness` to configure child harness processes, and available to taskdef templates — `hooks/start.py` builds the jinja context from the container's `LMER_`-prefixed environment, so this scoped name is what a taskdef sees and the host input `LMER_AGENTS` is not in the context at all. No taskdef in this repo reads it; the taskdefs that render fan-out instructions live in the work repo, and a taskdef gating such a section must gate on `LMER_SPAWN_AGENTS` (or on `LMER_SPAWN_AGENTS or LMER_AGENTS` to stay renderable under a pre-#283 image) — a gate on `LMER_AGENTS` alone goes falsy and drops the section with no error anywhere. The presets file itself never enters the container — the agent can only spawn what was named at launch. The scoped spelling is what keeps the selection from spreading: container env is ambient, so under the host input name a nested `lmer` invocation (or a test run) inherited the outer session's fan-out and tried to resolve those names against a presets file that is not there (issue #283). `spawn-harness` strips both spellings from every child it runs. Note the overlays may carry preset-supplied credentials, the same exposure class as CLI-preset env forwarding.

- **`LMER_SLACK_CHANNEL`** / **`LMER_SLACK_THREAD_TS`** - Set **by lmer inside the container** (not host inputs): the channel ID and thread timestamp parsed from the first Slack thread permalink target given to `lmer chat`. Their presence switches the `chat` taskdef into Slack conversation mode and supplies the default channel/thread for `lmer-slack` invocations (overridable per-invocation with `--permalink`). Empty/unset when no Slack target was given.

- **`LMER_SLACK_PERMALINK`** - Also set **by lmer inside the container**: the original Slack thread permalink URL the channel/thread values were derived from, kept for reference and diagnostics.

- **`LMER_SUPERVISOR_PID`** - Set **by `lmer-supervisor` inside the container** (not a host input): the supervisor's own PID, exported before it forks Claude so the wrapped process and everything it spawns inherit it. An in-container command can send this PID `SIGUSR1` to request a graceful self-shutdown — the supervisor injects Claude's quit chord (Ctrl-C twice), escalating to SIGTERM/SIGKILL if needed, and reports a clean exit. `lmer-slack end-session` uses this to let a Slack chat session free its orchestrator slot on demand. Unset when Claude runs without the supervisor (`LMER_DISABLE_SUPERVISOR=1`).

- **`LMER_PLATFORM_UI_DIST`** - Path (an absolute one is expected; a relative value is resolved against the daemon's working directory, the same tolerance `LMER_PLATFORM_WEB_DIR` has) to an already-built control-UI bundle (a Vite `dist/` directory holding `index.html`) for the **platform daemon** to serve. Read by the daemon process itself (`lmer_platform.ui_build.dist_dir`), not by session containers, so it needs no container passthrough. It is the *first* place the daemon looks — ahead of the copy `lmer platform setup-ui` installs into `~/.lmer/platform/ui` and ahead of a developer's `web/dist` — because an explicitly configured bundle is a deliberate choice, and because a container mounting the host's platform state dir must not end up serving a UI the host's (possibly older) lmer built against a different API. The `platform` OCI overlay addon (`Containerfile.addons`, issue #150) builds the UI during the image build and its entrypoint sets this to `/opt/addons/platform/ui`, so a pull/build replaces the host-toolchain `setup-ui` step entirely. A path that does not exist, or a directory with no `index.html`, is skipped rather than turning the UI off — the daemon falls through to the next candidate and, failing all of them, serves the JSON API and says so at startup. Blank counts as unset, and **unset has no effect**: resolution is exactly what it was before this variable existed.

- **`LMER_PLATFORM_ASSISTANT_MODEL`** / **`LMER_PLATFORM_ASSISTANT_EFFORT`** / **`LMER_PLATFORM_ASSISTANT_HARNESS`** / **`LMER_PLATFORM_ASSISTANT_PRESET`** / **`LMER_PLATFORM_ASSISTANT_AGENTS`** - How the **platform daemon** runs its orchestrating assistant ("Ratchet"), per platform instance (#234). Each maps to the flag of the same name on the assistant's `lmer` invocation (`--model`, `--effort`, `--harness`, `--preset`, `--agents`) and is read by the daemon process itself, not inside session containers, so none needs container passthrough. Resolution per key is the platform's usual chain — an explicit `POST /api/assistant/start`/`rotate` body value > this env var > the `assistant_model`/`assistant_effort`/`assistant_harness`/`assistant_preset`/`assistant_agents` keys in `~/.lmer/platform/config.json` (written by `POST /api/assistant/config` or Platform settings → Assistants → Launch defaults) > unset, which is the pre-#234 behaviour (the session runs whatever its environment and harness settle on). Resolved **fresh at every assistant start and rotate**, so a persisted change applies to the next incarnation without a daemon restart — but an export set here shadows the persisted value for as long as the daemon carries it (`GET /api/assistant/config` names each value's source for exactly this reason). Harness and preset names are checked against the host's own authorities (installed harnesses, case-insensitively; `LMER_PRESETS_FILE`); an agents selection is asked of `lmer`'s own `--agents` resolver, so a member matching no preset is accepted when its model family implies a harness (the model route — `fable` works on a preset-less host) and refused otherwise. A value the spawned `lmer` would exit 2 on is refused at the explicit surfaces (the API answers 400 naming the field and the catalog) and warned-and-skipped in the standing layers; model names stay verbatim (no host-side authority exists — the harness refuses what it does not know). Effort accepts only the `LMER_REASONING_EFFORT` levels, case-insensitively, stored lowercased; as a flag it beats the assistant container's environment and a preset's env. Unusable values (blank, non-text, dash-leading, over-long, an agents selection `lmer` would refuse, an unknown effort level, or an unknown harness/preset name) make that layer resolve as unset — falling through to the next layer down — rather than refusing to start the assistant. Blank counts as unset.

- **`LMER_PLATFORM_ASSISTANT_MEMORY`** / **`LMER_PLATFORM_ASSISTANT_CPUS`** - The container allocation the **platform daemon** gives its orchestrating assistant ("Ratchet"), independent of the worker defaults above (#453). Same grammars as `LMER_MEMORY` / `LMER_CPUS`, and they travel as `--memory` / `--cpus` on the assistant's own `lmer` invocation, so raising the global worker defaults (`LMER_MEMORY=4g`, `LMER_CPUS=4`) or selecting a model or preset for the assistant leaves them in force. They apply to the assistant by its **session kind**, so a worker spawned with the `orchestrate` taskdef is unaffected, and they reach every incarnation: initial start, rotate, and the supervisor's respawn after a crash. Read by the daemon process itself, so neither needs container passthrough. Unset — or set to something the grammar rejects, which warns and reads as unset rather than making the assistant unstartable — leaves the assistant on the ordinary worker ladder. `GET /api/assistant/config` reports both under a read-only `resources` group with each value's source; unlike the four launch settings they are environment-only, with no `config.json` key and no write route. A change applies to the **next** incarnation: it does not resize the running one.

- **`LMER_PLATFORM_USAGE`** / **`LMER_PLATFORM_USAGE_INTERVAL`** / **`LMER_PLATFORM_USAGE_PROJECTION_MINUTES`** / **`LMER_PLATFORM_USAGE_PRICES`** - The **platform daemon**'s live usage view (issue #315; see [USAGE-TRACKING.md](./USAGE-TRACKING.md)). `LMER_PLATFORM_USAGE` (`get_bool_env`, default on) runs the read-only transcript collector; `LMER_PLATFORM_USAGE_INTERVAL` is its tick in seconds (default `30`); `LMER_PLATFORM_USAGE_PROJECTION_MINUTES` is the window the limit-headroom projection fits over (default `30`); both must be positive integers, and a bad value stops the daemon at startup like the other integer settings read with `_env_int`. `LMER_PLATFORM_USAGE_PRICES` is the path to an operator-supplied price table (YAML, prices per million tokens per bucket, exact model ids or globs); **no prices ship**, so unset means costs are null and only tokens are shown, and a malformed table is reported on the usage routes rather than guessed around. Read by the daemon process itself, so none needs container passthrough.
- **`LMER_PLATFORM_CHECKIN_WINDOW_SECONDS`** - How long a run may go unchecked before the **platform daemon** spools a digest naming it (#244), in seconds. Default `3600` (one hour); `0` turns check-in digests off entirely. Read by the daemon process itself on every detection tick, not inside session containers, so it needs no container passthrough. Resolution is the platform's usual chain — this env var > the `checkin_window_seconds` key in `~/.lmer/platform/config.json` (written by `POST /api/assistant/config`) > the default — and it is re-read on each tick, so a persisted change applies without a daemon restart or an assistant rotation (`GET /api/assistant/config` reports the value under `checkin` with the layer that decided it). What the window measures is the time since the **assistant** last named the run on a run-addressed route, or since a digest last named it, or since the daemon first saw it — whichever is most recent; the operator's own reads through the browser do not count, which is why the assistant runs on a credential of its own. A dormant review run that recorded `review_posted` (no open question, no attention card, a GitLab MR as its target) is left out while its MR has not moved since that review (#401). Moving means a push after `review_posted` (a new diff version), or a comment (a non-system note) created after `review_posted` that the review did not write. The review's own notes are known by id: in a review session `gitlab-review` records each MR note it posts as a `review_note` event on the run (see `lmer-docs/GITLAB-REVIEW.md`), so the reviewer's "verified" replies do not count, however late its session ends. Thread resolves, GitLab system notes such as cross-references, and the MR's `updated_at` do not count either. A note the review did not record counts as the author's, and so does any comment when the newest page of 100 notes does not reach back to the review. The daemon reads the MR's state, newest diff version and newest page of notes with its GitLab token, at most once per MR per window and up to 8 MRs at a time; a host that is unreachable or rejects the token is asked once per pass. It keeps the answers in `~/.lmer/platform/mr_activity.json` and names the run again as soon as the author moves. A merged or closed MR also leaves its review out, and a merged MR is never read again. A missing token or a failed read leaves the run named. Numeric text is accepted (`"7200"`); anything else warns and resolves as if this layer were unset, rather than stopping the daemon over a reminder interval. Blank counts as unset.

- **`LMER_PLATFORM_NUDGE_AFTER_SECONDS`** / **`LMER_PLATFORM_NUDGE_PENDING_THRESHOLD`** - When the **platform daemon** types a reminder into its orchestrating assistant's session because spooled digests have gone unretrieved (#317). Defaults `180` (three minutes) and `1` digest: a nudge fires once that many digests have waited that long beside a quiet assistant. The reminder says only that *something is waiting* — it never carries a digest, and `POST /api/assistant/pending` remains the only way to take one. `LMER_PLATFORM_NUDGE_AFTER_SECONDS=0` turns the nudge off and is the only off-switch. Both resolve on the platform's usual chain — this env var > the `nudge_after_seconds` / `nudge_pending_threshold` keys in `~/.lmer/platform/config.json` (written by `POST /api/assistant/config`, which serves them under `nudge`) > the default — and are re-read every detection tick, so a change needs no daemon restart. Read by the daemon itself, so neither needs container passthrough. Full behaviour — the five conditions, the once-per-interval stamp and how a lost reminder self-heals, the error paths, and the threshold's floor and ceiling — is in [Digest nudges in docs/PLATFORM-QUICKSTART.md](./PLATFORM-QUICKSTART.md#digest-nudges).

- **`LMER_PLATFORM_ROTATION_CONTEXT_THRESHOLD`** - How full the orchestrating assistant's context window may get before the **platform daemon** recommends a rotation (#446), as a percentage of that window. Default `0`, which is off and is the only off-switch; `1`-`100` are the usable values, and the ceiling is `100` because the reading it is compared against is itself a percentage. The reading is the one the assistant's harness publishes on its own status line (`context.percent` in [docs/SESSION-STATUS.md](./SESSION-STATUS.md)); a harness that publishes none is reported once per session and never alerted on, and a reading older than ten minutes is treated as no reading at all — measured on the reading's own timestamp where the harness dates it (codex) and on the document's otherwise (claude), so a status line that keeps re-publishing a figure it can no longer refresh cannot look fresh. When the published figure is at or above the threshold the daemon types **one** `[lmer platform]` line into the assistant's session recommending a rotation at its next clean breakpoint, repeated at most once every fifteen minutes while the reading stays there; no digest and no rotation are ever forced — the assistant decides when the breakpoint is. Read by the daemon process itself on every detection tick, so it needs no container passthrough, and it resolves on the platform's usual chain (this env var > the `rotation_context_threshold` key in `~/.lmer/platform/config.json`, written by `POST /api/assistant/config`, which serves it under `rotation` > the default), re-read per tick so a change needs no daemon restart or rotation. Full behaviour: [Context-fullness reminders in docs/PLATFORM-QUICKSTART.md](./PLATFORM-QUICKSTART.md#context-fullness-reminders).

- **`LMER_PLATFORM_UPLOAD_TYPES`** / **`LMER_PLATFORM_UPLOAD_MAX_BYTES`** - What a file attached to a chat may be, per platform instance (#246). `LMER_PLATFORM_UPLOAD_TYPES` is a comma-separated list of type names; the default is `any`, which admits every file whatever its type (#737), and a host can be narrowed to any of `png,jpeg,gif,webp,pdf,txt` instead (`any` anywhere in the list wins). A file none of those recognises (a zip, a tarball, a binary) is only accepted under `any`. A name outside `any,png,jpeg,gif,webp,pdf,txt` warns and is dropped — the daemon does not refuse to start over it, and it is never quietly widened, so a list whose every entry was a typo accepts nothing and the refusal says so; beside `any` an unknown name is ignored without a warning, since `any` already admits everything. A value of the wrong shape, or a `config.json` that cannot be read, narrows uploads to `png,jpeg,txt` with a warning rather than opening them to `any`. An empty list (set the `upload_types` key in `~/.lmer/platform/config.json` to `[]`; a blank env var counts as unset and falls through) is a valid configuration meaning this host takes no uploads. `LMER_PLATFORM_UPLOAD_MAX_BYTES` bounds one file, default `8388608` (8 MiB), floor 1 byte and ceiling `67108864` (64 MiB) — the payload travels base64 in a JSON body and is held in memory while it is checked, so above that ceiling the transport is what needs changing rather than the number. Both are read by the daemon process itself **on every upload request** — not inside session containers, so neither needs container passthrough — and both resolve on the platform's usual chain (env var > `config.json` > default) at that moment, so a change persisted through `POST /api/assistant/config` (which accepts `upload_max_bytes`) or edited into `config.json` applies to the next upload without a daemon restart. `GET /api/assistant/config` reports both under `uploads`, with the layer that decided the cap. **Which type a file *is* comes off its bytes, never its name or the browser's declared MIME type** (`lmer_platform.uploads.sniff`), so a PNG called `notes.txt` is a PNG and a narrowed list cannot be got past by renaming a file. The type also sets the stored name's extension and whether the chat pane shows the file inline (images only; everything else is a download). Where the files land and who can read them: [Chat file upload in docs/PLATFORM-QUICKSTART.md](./PLATFORM-QUICKSTART.md#chat-file-upload).

- **`LMER_PLATFORM_STUCK_TEARDOWN_SECONDS`** - Seconds of continuously failed control-plane probes before an acknowledged ending session with a live launcher is shown as **stuck teardown** and produces a digest naming the session. Default `60`. Read by the daemon at startup: explicit configuration override > this environment variable > `stuck_teardown_seconds` in `~/.lmer/platform/config.json` > default. Accepts positive integers; invalid values are refused, and blank means unset. Restart the daemon after changing it. This variable does not enter session containers. Wind down alone does not start the timer, and the daemon does not force an exit. See [PLATFORM-QUICKSTART.md](PLATFORM-QUICKSTART.md) for sampling, recovery, and upgrade behavior.

- **`LMER_PLATFORM_TIME_IDLE_GRACE_MINUTES`** / **`LMER_PLATFORM_TIME_MIN_ENTRY_SECONDS`** / **`LMER_PLATFORM_TIME_PAUSE_HOURS`** / **`LMER_PLATFORM_TIME_TITLE_MAX_AGE_DAYS`** / **`LMER_PLATFORM_TIME_SWEEP_SECONDS`** - Human time tracking's platform-wide numbers (#604), read by the **platform daemon** only, so none needs container passthrough. `IDLE_GRACE_MINUTES` (default `15`, at least `1`) is how long after a person's last activity an automatic timer stops, stamped at that last activity; a project's own `time_idle_grace_minutes` setting overrides it. `MIN_ENTRY_SECONDS` (default `60`, `0` writes every entry) is the shortest entry written to `timesheet.d/`; shorter ones are kept locally and shown on the entries page. `PAUSE_HOURS` (default `0`, no pause) is how long automatic tracking pauses after a manual stop, unless a manual start ends the pause first; a person who wants no automatic time turns it off instead (`lmer-ctl time auto off`). `TITLE_MAX_AGE_DAYS` (default `30`, at least `1`) is how long unused recent titles, client labels and handler field values are offered and reused, and how long kept entries and suppressed-start prompts are kept. `SWEEP_SECONDS` (default `30`, at least `1`) is the idle sweep's interval. Each resolves on the platform's usual chain (this env var > the `time_idle_grace_minutes` / `time_min_entry_seconds` / `time_pause_hours` / `time_title_max_age_days` / `time_sweep_seconds` key in `~/.lmer/platform/config.json` > the default) and is re-read as the tracker runs, so a change needs no daemon restart. An unusable env value warns and falls through; an unusable `config.json` value warns and turns time tracking off until it is fixed (a hand edit needs a daemon restart; a Settings write applies at once), while the daemon keeps serving everything else. Platform settings → Time tracking sets the `config.json` layer (`PATCH /api/time/defaults`, `lmer-ctl time defaults set`); `POST /api/assistant/config` has no key for them. Full behaviour, the person registry (`people`, `default_person`) and the per-project settings: [docs/TIME-TRACKING.md](./TIME-TRACKING.md).
- **`LMER_PLATFORM_TIME_COUNT_ACTIONS`** - Whether actions taken in the control UI count as time-tracking activity, besides messages (#753): a task's done or note, typing into a session's terminal, run controls, and housekeeping that only extends a running timer. Strict `true`/`false` (any case); default `true`. Read by the **platform daemon** only, so it needs no container passthrough. It resolves like the time numbers above (this env var > `time_count_actions` in `~/.lmer/platform/config.json` > the default) and is re-read on every action; an unusable env value warns and falls through, an unusable `config.json` value turns time tracking off until it is fixed. Set it in Platform settings → Time tracking (`lmer-ctl time defaults set --count-actions on|off`). Messages count whatever it says. The list of what counts: [docs/TIME-TRACKING.md](./TIME-TRACKING.md#what-counts-as-activity).

- **`LMER_PLATFORM_TIME_WRITER_NAME`** / **`LMER_PLATFORM_TIME_WRITER_EMAIL`** - The commit identity of the platform daemon's timesheet writer (#604), which commits each finished time entry to `timesheet.d/` in the work repo from its own clone (`~/.lmer/platform/timesheet-clone`). Defaults `lmer timesheet` and `timesheet@lmer.invalid`, set with `git config` in that clone and passed to its commits as `GIT_AUTHOR_*` / `GIT_COMMITTER_*`, so the writer never takes an identity from its environment or a global git config. Override them when the forge's push rules reject that author. Env var > the `time_writer_name` / `time_writer_email` key in `~/.lmer/platform/config.json` > the default, read when the daemon starts and whenever Platform settings → Time tracking writes them; a hand edit needs a restart. A value must be non-empty text of at most 200 characters with no control characters or angle brackets, and the email needs an `@` and no spaces; an unusable env value warns and falls through, an unusable `config.json` value turns time tracking off. Daemon-only; not forwarded into containers.

- **`LMER_PLATFORM_TIME_WRITER_TOKEN`** - The push token for the platform daemon's timesheet writer (#604). Unset, the writer uses the mirror's credential (`LMER_WORK_REPO_TOKEN`, then the deprecated `GITLAB_TOKEN_worklog`, then the host's usual token lookup). The mirror only needs to read the work repo, and the writer needs **push access to its default branch**, so set this when the mirror's token is read-only. Environment only, by design: it is never a `config.json` key, so nothing can write it to disk. It is passed on each fetch and push and never stored in the clone's `.git/config`, and git output is scrubbed before it is logged. A push it cannot make keeps entries queued in the outbox and shows as `writer_refusal` in `GET /api/time/status`. Daemon-only; not forwarded into containers. See [The timesheet writer in docs/TIME-TRACKING.md](./TIME-TRACKING.md#the-timesheet-writer). The `lmer-ctl time` verbs that read and drive the tracker and its settings are listed in [docs/TIME-TRACKING.md](./TIME-TRACKING.md#lmer-ctl-time).

- **`LMER_SESSION_KIND`** - Set by the platform daemon to `assistant` or `worker` and forwarded by the host lmer process into the supervisor. It identifies whose outgoing records the session bus stamps (`uber-lmer` or `agent`); it is not a message-body field or a credential. Assistant thread configuration and rotation are described in [COMMS.md §9](COMMS.md#9-chat-thread-connectors-slack-and-matrix).

- **`LMER_UPLOADS_DIR`** - Set **by the platform daemon** and forwarded into the container by lmer (not a host input, and there is no flag for it): the *container* path of the chat upload store the platform bind-mounts for a session it spawned — `/home/developer/.lmer-uploads`, a dedicated directory for `LMER_ASK_DIR`'s reason (the result must not depend on mount order). Its presence is the switch deciding whether a session is told it can be handed a file at all: the session-context builders (`libexec/claude-runner.sh`, `libexec/harness-common.sh`) render the upload-store prompt fragment only when it is set and non-blank. A session spawned before this feature existed, or one whose store could not be created, has it blank — and `POST /api/sessions/{id}/uploads` refuses with the restart rather than storing a file nothing reads. Setting it by hand does nothing useful: a value without the matching mount is an agent told to read a directory that is not there.

- **`LMER_STATUS_DIR`** - Set **by the platform daemon** and forwarded into the container by lmer (not a host input, and there is no flag for it): the *container* path of the directory the platform bind-mounts for this session's status document — `/home/developer/.lmer-status`, a dedicated directory for `LMER_ASK_DIR`'s reason. The claude status-line renderer (`hooks/statusline.py`) publishes `status.json` there on every render — context used, the 5h/7d usage windows, reasoning effort — and the platform reads it off the host side of the mount to draw the status strip in the run view, the run list and Ratchet's chat pane (issue #248). Its presence is the switch: unset, blank, or naming a directory that is not there and the renderer publishes nothing, which is exactly how a session from an image without the feature behaves. It does **not** follow `LMER_STATUSLINE` — that selects what the terminal line renders, while the platform strip is composed platform-side. Setting it by hand does nothing useful: a value without the matching mount is a document written into a container-private directory nothing reads. The document's format is [SESSION-STATUS.md](./SESSION-STATUS.md).

- **`LMER_ACTIVITY_FILE`** - Set **by the in-container supervisor** for the harness it wraps, and only when a control plane will read it (not a host input): the path of a fresh, private `activity.json` that the harness integration (Claude's hooks, pi's extension, a drop-in's own code) writes its working/waiting/idle state to. Never set for codex, which reports through its app-server adapter, and ignored by fan-out children. Unset means publish nothing. Format and rules: [SESSION-ACTIVITY.md](./SESSION-ACTIVITY.md).
- **`LMER_ACTIVITY_STALE_SECONDS`** - Non-negative seconds, default `60`; a value that is not a finite non-negative number is warned about and ignored. Read by the in-container supervisor and forwarded into the container by lmer. A harness-reported `working` counts only while the terminal has produced output within this many seconds; past it, the session's activity reads `unknown` (`unconfirmed`) until the harness reports again, so an interrupted or crashed harness is not left showing "Working". See [SESSION-ACTIVITY.md](./SESSION-ACTIVITY.md).
- **`LMER_ACTIVITY_DEBOUNCE_SECONDS`** - Non-negative seconds, default `5`; `0` turns the debounce off. Read by the in-container supervisor and forwarded into the container by lmer. A new activity state is reported only once it has held this long, so the indicator does not flip back and forth on short blips and its elapsed time does not restart.
- **`LMER_PLATFORM_STATUS_STRIP`** - Daemon-read boolean (`get_bool_env`, default on): the fleet-wide off switch for the status strip (issue #507). Off (`0`/`false`/`no`), sessions the daemon spawns get no status directory and no mount, `LMER_STATUS_DIR` is blank so the renderer publishes nothing, and `statusline` is `null` in `/api/state` rows and `/api/assistant` — including for sessions started before the switch was flipped. It also silences Ratchet's context-rotation reminder (`rotation_context_threshold`), which reads the same document; the daemon's once-per-session `platform_assistant_rotation_unreadable` warning then names this switch as the cause. Read from the daemon's own environment, so it applies from the daemon's next start; it is not forwarded into containers. Independent of `LMER_STATUSLINE`, which still controls only the in-container terminal line.

- **`LMER_ASK_DIR`** - Set **by the platform daemon** and forwarded into the container by lmer (not a host input, and there is no flag for it): the *container* path of the operator ask channel the platform bind-mounts for a session it spawned — `/home/developer/.lmer-ask`, a dedicated directory rather than a subdirectory of the `~/.lmer` mount, so the result does not depend on mount order. Its presence is the single switch deciding whether a session gets the `lmer-ask` contract at all: the session-context builders (`libexec/claude-runner.sh`, `libexec/harness-common.sh`) render the ask-channel prompt fragment only when it is set and non-blank, and the `lmer-ask` CLI exits rather than inventing a directory nobody is watching when it is unset. So an unset value means the session asks its questions into its own terminal — worth checking first when an orchestrated session's question never reaches the web view. Setting it by hand does nothing useful: a value without the matching mount is a session that blocks forever on answers nobody can write. The operator's half of the channel — answering — is in [Using it in docs/PLATFORM-QUICKSTART.md](./PLATFORM-QUICKSTART.md#using-it).

- **`LMER_COMMS_LOG`** - Set **by the supervisor** inside the container, never a host input: the path of the session's bus log (`/home/developer/.lmer-session/messages.jsonl`) when the session directory is mounted, so stdlib-only hooks (`hooks/signal_guard.py`) can read the newest milestone and open question without knowing the mount. Absent when nothing is mounted. See [COMMS.md](./COMMS.md).
- **`LMER_COMMS_DRAIN_GRACE`** - Seconds (default `5`, at most `60`) the supervisor keeps its control plane up after the harness exits, so the platform daemon can fetch and ack the session's last records over HTTP — the daemon reads no file the container wrote. Read inside the container; a malformed value falls back to the default.
- **`LMER_COMMS_TERMINAL_MIRROR`** - Boolean (`get_bool_env`, default on): whether the supervisor reconstructs terminal submissions and confirms them against the harness transcript before mirroring them to connected threads. Candidates stay on the local bus; confirmed messages retain the `· typed` label. Harnesses without a supported reader retain immediate reconstructed mirroring. `0` disables both tracking and confirmation. Forwarded into the container.
- **`LMER_PLATFORM_TERMINAL_CONFIRM_SECONDS`** - Positive integer seconds, default `30`, for terminal submissions to acquire matching transcript evidence. The daemon resolves this environment variable over `terminal_confirm_seconds` in `~/.lmer/platform/config.json` over the default, using the same layering as its other timings. Blank or invalid environment values fall through; invalid explicit API writes are refused. `POST /api/assistant/config` sets the stored value; GET reports it under `terminal.confirm_seconds` with its source. The daemon passes the resolved value at launch and propagates changes to running supervisors on the next bus poll for subsequent submissions. Existing candidates keep their original deadlines. Forwarded into containers; it also configures standalone supervisors, where an invalid value falls back to `30`. See [terminal confirmation](./COMMS.md#5-the-terminal-as-a-source) for expiry, transcript support and fidelity values.
- **`LMER_PLATFORM_ASSISTANT_NAME`** - The assistant's human-facing display name, default `Ratchet` (#581). Read by the **platform daemon** over `assistant_name` in `~/.lmer/platform/config.json` over the default; served to the control UI in `GET /api/state` → `config.assistant_name`; exported at spawn into every session container, where the supervisor renders the assistant's bus records as `[<name>] …` (and workers' instructions name it). Blank or over 40 characters counts as unset. Wire identifiers — the `uber-lmer` channel value, API fields, routes — do not follow it; only what people read does. Sessions started before a change keep the old tag until they rotate; readers accept both.
- **`LMER_SUPERVISOR_SCOPES`** - Set **by the platform daemon** at spawn, never a host input. It is the scopes the worker's project grants its assistant at launch, as a comma list of `answer`, `confirm`, `steer`, `scope` and `lifecycle`, and empty when nothing is granted (#603). It comes from the spawn's `--supervisor-scopes` override (or the deprecated `--supervisor-authority` level), else the project's `supervisor_authority` setting, else nothing. It is forwarded into the container, where the orchestrator-ask prompt fragment tells the worker its grant and that the per-message stamp (`[Ratchet · authority=…]`) is what counts. See [PROJECTS.md](./PROJECTS.md#supervisor-authority).
- **`LMER_SUPERVISOR_AUTHORITY`** - Set **by the platform daemon** at spawn, never a host input. It is the #594 level, `none`, `approvals` or `full`, that the worker's grant covers: `full` only when all five scopes are granted, and `approvals` only when `answer`, `confirm` and `steer` are, since a #594 `approvals` worker also takes a "go" from the assistant. It is kept so that an image which predates scopes still reads its level. It is never wider than `LMER_SUPERVISOR_SCOPES`. It is forwarded into the container like that variable.
- **`LMER_COMMS_CONNECT_BUDGET`** - Host-side seconds (default `900`) a chat connector waits for a supervisor that has not come up yet. The host `lmer` process starts the connector before it launches the container, and a first `podman run` of a new image can spend minutes remapping UIDs; when the budget lapses the connector says so on stderr and the thread stays silent rather than the session failing.
- **`LMER_CONNECTOR_HANDOFF_SECONDS`** - Seconds (default `10`) a chat connector child waits for the process that started it to record the child's identity and release it. The wait ends as soon as the parent releases the child, or at once if the parent dies. When it runs out the child exits with `connector handoff was not completed`, naming this variable and how long it waited. Blank and unreadable values, and values under 0.1 (a number meant as milliseconds) or over a day (86400), give the default. Test fixtures raise it, because the parent's fsyncs can take seconds on a busy host (#697).
- **`LMER_FASTAPI_TOKEN_SHA256`** - Set **by `lmer`** on the container: the sha256 of the control-plane bearer token, so the in-container supervisor can verify the credential the daemon and the connectors use without ever holding it. The token itself no longer crosses — anything running in the container can read the container's initial environment — and the supervisor mints a separate token for the harness, which may speak only as the agent. See [COMMS.md](./COMMS.md) §3.
- **`LMER_CHAT_CHANNEL`** - Set by a chat-thread target handler and forwarded into the container: `slack` or `matrix`. What the chat taskdef's conversation mode and the reply-routing Stop hook key on.
- **`LMER_CHAT_ATTACH_ACK`** - Host-side boolean (`get_bool_env`, default on): whether a chat connector posts a one-line ack in its thread once it has attached. Both listeners set it to `0` on the `lmer` process they spawn, because they announce that thread themselves and with more to say (which preset the session got, how long the first reply may take) — so a thread gets exactly one announcement per attachment. A detach notice is sent after a successful drain only when the connection was announced and no pending operation blocks delivery. `--attach-ack` / `--no-attach-ack` spells the same thing on `lmer-slack-connector` and `lmer-matrix-connector`, and wins over the variable.
- **`LMER_CHAT_ATTACH_FROM_NOW`** - Boolean (`get_bool_env`, default off) read by a chat connector: whether a **fresh** attachment starts reading the session bus at its current position rather than at the beginning. The platform daemon sets it for a connection made while the session is already running — without it, connecting a run that has been up for hours posts that run's whole journal into the thread, one message per record. A connection that exists for the session's whole life (a launch target, a CLI `lmer chat`) leaves it off, because its thread is meant to have seen all of it; and a connector resuming after its own death continues from its acked position either way. `--attach-from-now` / `--no-attach-from-now` spells the same thing on both connector entrypoints.
- **`LMER_CHAT_ATTACH_SINCE`** - Initial cursor for an attachment without a durable same-session checkpoint. A current supervisor acknowledgement takes precedence over this hint. Once established, the connector's validated checkpoint governs recovery; see [CONNECTOR-RECOVERY.md](CONNECTOR-RECOVERY.md).
- **`LMER_SLACK_POLL_SECONDS`** - Host-side: how often a Slack connector polls `conversations.replies` while its thread is active (default `3`, minimum `1`; Slack Tier 3 is about 50 calls a minute per workspace, shared by every connector on the token and capped on each host by `LMER_SLACK_REPLIES_BUDGET` — see docs/COMMS.md, "The `conversations.replies` budget"). While the thread's channel pushes replies over the daemon's Socket Mode connection, the connector reads on each pushed reply and once a minute instead.
- **`LMER_SLACK_IDLE_POLL_SECONDS`** - Host-side: the slowest a Slack connector polls a thread that has been quiet for two minutes (default `30`, minimum `1`, maximum `300`). The interval doubles on each empty poll up to this value and returns to `LMER_SLACK_POLL_SECONDS` on the next new message or the connector's own next post. A value at or below `LMER_SLACK_POLL_SECONDS` turns the slowdown off. Read by `lmer-slack-connector`, whether the platform daemon or a host `lmer` starts it.
- **`LMER_SLACK_REPLIES_BUDGET`** - Host-side: the most `conversations.replies` calls made with one bot token in any 60 s window, by every process on this host together — the daemon, its connectors, thread reads, launch checks and a host `lmer` (default `40`, clamped to `1`–`1000`; a non-number means the default). The record is per host, so with N hosts on one token set about `40 / N` on each (`20` for two), and scale `LMER_SLACK_REPLIES_RESERVE` the same way. Read wherever a Slack thread is read with the bot token. See docs/COMMS.md, "The `conversations.replies` budget".
- **`LMER_SLACK_REPLIES_RESERVE`** - Host-side: how many of those calls a connector's poll leaves for thread reads, launch checks and other callers someone is waiting on (default `10`, clamped below `LMER_SLACK_REPLIES_BUDGET`).
- **`LMER_MATRIX_HOMESERVER`**, **`LMER_MATRIX_USER_ID`**, **`LMER_MATRIX_ACCESS_TOKEN`** - Host-side: the bot account the matrix connector and `lmer-matrix-listener` act as. Required when a matrix thread is a target; never forwarded into the container (seeded `None`, like the Slack tokens).
- **`LMER_MATRIX_BRIDGE_URL`** - Host-side: where this host reaches `lmer-matrix-bridge`'s listener (for example `http://127.0.0.1:29331`). With it, the matrix connector and `lmer-signal read`/`post --thread`/`thread open`/`dm` work in end-to-end encrypted rooms: the bridge encrypts and decrypts with its own device, and nothing is ever sent in the clear. It requires `LMER_MATRIX_USER_ID`/`LMER_MATRIX_ACCESS_TOKEN` to be the bridge's appservice user and `as_token`, and anything else is refused by name. Unset means encrypted rooms are refused, as before. Never forwarded into the container. See [MATRIX-CHAT.md](./MATRIX-CHAT.md#encrypted-threads).
- **`LMER_MATRIX_AUTHENTICATED_MEDIA`** - Host-side boolean: the operator's assertion that the homeserver requires authentication for media. Until set, the agent's attachments to a matrix thread are withheld with a one-line note; inbound files are always stored.
- **`LMER_MATRIX_ALLOWED_USERS`** - Host-side, read by the matrix listener, assistant mention routing and `lmer-signal dm`: comma-separated MXIDs allowed to start a session by mentioning the bot, invoke the assistant through a top-level or threaded mention, reply under an assistant DM parent, and receive a one-shot DM from a run. Exact MXID match; unset or empty means nobody, and the listener or assistant route refuses the inbound message with a log line naming this variable and no room reply. Never passed through the container environment. **Once the operator saves the first grant** (projects mode only), assistant mention routing no longer reads this list: grants decide mentions, and the list keeps deciding replies under assistant DM parents and `lmer-signal dm`. See [PEOPLE-AND-GRANTS.md](./PEOPLE-AND-GRANTS.md).
- **`LMER_MATRIX_OPERATOR_USERS`** - Host-side, read by the matrix thread connector (the one the platform daemon supervises and the one the host `lmer` process starts; both inherit it from their environment): comma-separated MXIDs whose thread replies may answer an operator-only question (`lmer-signal ask --operator-only`). Parsed like `LMER_MATRIX_ALLOWED_USERS`: split on commas, blanks dropped, exact MXID match. **Fails closed**: unset or empty means no matrix reply answers an operator-only question, and the connector says so once in the thread and logs a warning naming this variable; answer such a question on Slack or the platform. A listed sender's reply binds; anyone else's, and anything lmer's own account posts even if listed, arrives as an ordinary message. Ordinary questions are unaffected. Not part of the container-env passthrough; nothing inside a session reads it. See [COMMS.md](./COMMS.md) §6. **Ignored once the operator saves the first grant** (projects mode): then the `operator` scope decides, on Matrix and Slack alike, except in a run launched from a shell, which grants do not reach. See [PEOPLE-AND-GRANTS.md](./PEOPLE-AND-GRANTS.md#connected-threads).
- **`LMER_MATRIX_ROOMS`** - Host-side, read by the platform ingress and legacy Matrix listener: optional comma-separated rooms to join and watch. The daemon accepts room IDs or aliases. Default: every room the account has joined.
- **`LMER_ASSISTANT_MENTION_ROUTING`** - Host-only, read by the daemon and legacy Slack/Matrix listeners; default `false`. Accepts `1`, `true`, `yes`, `on` or `0`, `false`, `no`, `off`, or empty, case-insensitive. Starts daemon ingress for eligible mentions and exact assistant-DM replies to Ratchet. Restart the daemon after changing it; never passed through to containers. See [assistant mention routing](ASSISTANT-MENTIONS.md) for DM exclusion and disabled-mode behavior.
- **`LMER_ASSISTANT_MENTION_BACKLOG`** - Host-only, read by the daemon and legacy listeners; default `10`, integer `0`–`100`. Bounds messages preceding a top-level non-DM mention; `0` omits backlog. Restart the daemon after changing it; never passed through to containers. See [assistant mention routing](ASSISTANT-MENTIONS.md).
- **`LMER_MATRIX_ROOM_ID`**, **`LMER_MATRIX_THREAD_EVENT`**, **`LMER_MATRIX_PERMALINK`** - Set by the matrix target handler and forwarded into the container: which thread this session serves. Context, not a credential.

- **`LMER_SERVICE_GROUP`** - Set **by lmer inside the container** (not a host input; sourced from `--service-group`, or a preset's `service_group`): the compose project this session is attached to. `target-switch` resolves the group's members from it on every call, the service-mode taskdef prompt renders the group's instructions off it, and `target-exec`/`target-logs` use its presence to tell "no target chosen yet" from "not in service mode". Unset for single-service and non-service sessions.

- **`LMER_SERVICE_TARGET_FILE`** - Also set **by lmer inside the container**, for group sessions only: the file `target-switch` records the current target in (service name, container id and workdir, one per line), defaulting to `/home/developer/.lmer-session/service-target`. `target-exec` and `target-logs` read it on every invocation — which is what makes a switch visible to shells that started before it — and fall back to `LMER_SERVICE_CONTAINER` when it does not exist. See [Service groups](./SERVICE-MODE.md#service-groups-one-session-a-whole-stack).

- **`LMER_NO_REPO`** - Set **by lmer inside the container** (not a host input) to `1` when the session deliberately has no repository — currently only when a Slack thread permalink is the sole `lmer chat` target and no git origin could be inferred from the current directory. The container's clone step is skipped (`/workspace` stays empty) and the chat taskdef drops its repository-specific instructions. Unset for all repository-backed sessions.

#### Codex ask continuation

The lmer image installs `hooks/codex_ask_guard.py` through the system-managed
`/etc/codex/requirements.toml` and pins Codex's `hooks` feature on. In an
interactive orchestrated session, an unread answer immediately triggers a
native Stop-block continuation; otherwise, while any question remains open,
the hook waits for the first answer. It always selects the oldest answer without
a `.read.json` receipt, whether that answer arrived before or during Stop, and
tells the agent to run `lmer-ask wait`. The hook never reads or embeds the
answer; `lmer-ask wait` still prints it through the normal terminal path. A
close with no other open question, channel errors, repeated Stop-hook turns and
`LMER_NONINTERACTIVE` children fail open. The timeout also fails open, after
holding Stop for at most 3540 seconds. The managed source is trusted without
disabling the ordinary trust review for user or project hooks.

This is the one Codex lifecycle guard lmer currently installs. The signal,
run-state, SessionEnd and Slack guards described elsewhere remain Claude-only.

### Canonical Source Declarations (`sources.yaml`)

The work repo can declare the canonical taskdef and napkin sources in a `sources.yaml` file at its root. This makes the work repo itself the source of truth for where shared taskdefs and napkin notes come from, and turns the `LMER_TASKDEF_REPO` / `LMER_NAPKIN_REPO` / `LMER_TASKDEF_REF` environment variables into explicit, mismatch-checked overrides instead of the only configuration mechanism. Resolution runs in-container (in `clone_and_exec`, after the work-repo clone and before the auxiliary clones), where `sources.yaml` is guaranteed present and fresh.

#### Declaration tiers (env > `_lmer.yaml sources:` > `sources.yaml`)

A schema-2 work repo may declare the same sources in its `_lmer.yaml`
`sources:` section; the standalone `sources.yaml` remains the legacy tier.
Resolution is per source key, whole entry, highest tier first:

| tier | declaration | notes |
|---|---|---|
| env | `LMER_TASKDEF_REPO` / `LMER_TASKDEF_REF` / `LMER_NAPKIN_REPO` | operator-controlled; always wins |
| manifest | `_lmer.yaml sources:` | wins over a legacy entry; one stale-legacy WARN names the outranked `sources.yaml` key |
| legacy | `sources.yaml` | the pre-#370 tier; still read and validated in full |

A key only the legacy file declares keeps the legacy entry. Neither file
present (and no `sources:` section) is **silent legacy mode** — zero output.
`sources:` carries no version of its own: the manifest's `schema:` is
`lmer_schema.manifest`'s. The same-host trust rule, the credential and
ambiguous-URL refusals and the per-name `ref:` rule apply at EVERY tier, so a
manifest `sources.napkin.ref` refuses start just as the legacy one does.

```yaml
# _lmer.yaml
schema: 2
name: example
sources:
  taskdef:
    repo: https://gitlab.example.com/group/taskdefs.git
    ref: main
  napkin:
    repo: https://gitlab.example.com/group/napkin.git
```

The origin vocabulary names the tier whenever a manifest is present:
`declared (manifest)` / `declared (sources.yaml)`
(`lmer_cli.container.sources.declared_origin_label`), so the container banner
and `--show-env` cannot drift. `sources.knowledge` and `sources.plans` are
validated and warned about by name but not mounted by this release (they need
runner-side wiring that has not shipped yet).

> **ROLLOUT NOTE.** `work migrate --instance` folds `sources.yaml` into the
> manifest and removes the legacy file, so deploy a release carrying the
> manifest tier on **every** host before applying it. `--instance` checks
> `lmer_cli.container.sources.MANIFEST_TIER_SUPPORTED` locally and refuses
> otherwise; the fleet is the operator's responsibility.

#### Schema (version 1)

```yaml
schema: 1
sources:
  taskdef:
    repo: https://gitlab.example.com/group/taskdefs.git
    ref: main                # optional; overrides the LMER_TASKDEF_REF default
  napkin:
    repo: https://gitlab.example.com/group/napkin.git
```

- The `sources` mapping is deliberately **profile-shaped**: it is the exact shape intended to become the `sources` section of a future named profile. No profile implementation exists today — only the shape is reserved.
- Schema 1 covers `taskdef` and `napkin` only. `masterplan_mirror` is a documented **reserved** future key and is deliberately **not** part of schema 1.
- `ref` is valid under `taskdef` only in schema 1 (there is no `LMER_NAPKIN_REF`). It participates in the same resolution matrix as `repo`, per field — see below.
- Unknown keys under `sources:` and unknown top-level keys produce a **warning** (forward compatibility); an unknown `schema:` version **fails loud** (same pattern as `taskdef.yaml`).

#### Same-host trust rule

Declared repos must live on the **same host** as the work repo itself. The rationale: the work repo is agent-writable, and a declared source URL inherits the work-repo credential at clone time — an unrestricted declaration would let a committed `sources.yaml` route an operator token to an arbitrary host. Same-host-only kills that: the credential a declared URL receives is the one the work-repo URL already carries for that same host. A declaration on any other host is a **validation error** whose message points at the env-var override (`LMER_TASKDEF_REPO` / `LMER_NAPKIN_REPO`), which stays operator-controlled.

The comparison is on the **hostname alone** — scheme and port do not participate. An SSH work repo on `ssh://git@host:2222/...` therefore accepts an `https://host/...` declaration, which is an ordinary self-hosted layout and one the credential derivation below already handles. The rule is about *which host* receives the operator's credential; a second port on the host that already holds it is not a different trust boundary.

Accepting the declaration is not the same as handing it the credential, though. A declared HTTPS URL naming a **different port** than the work repo's — `https://host:5050/...` when the work repo is `https://host/...` — is cloned **anonymously, with the work-repo credential withheld**: a git host commonly runs other services on other ports, and `oauth2:<token>@host:5050` would send the operator's token to one of them as basic auth. (The same applies to a plain `http://` declaration against an HTTPS work repo.) A public repo on another port still clones; a private one fails through the loud declared-source failure path below, whose message names the withheld credential. If a declared source genuinely needs a credential on another port, set that source's env-var override, which is yours to set rather than the work repo's to state.

**Credential scope requirement:** a declared source is cloned with the credential **derived from the work-repo URL** for that same host — an HTTPS work-repo URL has its userinfo (`oauth2:<token>@`) copied onto the declared URL; an SSH-form work-repo URL causes the declared URL to be converted to the same SSH form so the same key applies. The work-repo credential must therefore have **read access** to every declared repo. If it does not, use the env-var override for that source instead (env-var URLs are credentialed host-side, exactly as today).

A declared-source clone failure is **loud**, never the warn-and-continue that legacy env-var auxiliary clones get: interactively, lmer prompts to either continue in legacy mode (as if that source were undeclared) or abort; headless, it exits 2 with a remediation message (fix the declaration, widen the credential's read scope, or set the env-var override). A declaration is a stated intent — silently proceeding without it would hand the session the wrong taskdefs or napkin.

#### Resolution

Resolution applies **per source** (`taskdef`, `napkin`) **and per field** (`repo`, plus `ref` for taskdef) — a ref-only mismatch is still a mismatch and triggers the mismatch row below.

| declared | env var | behavior |
|---|---|---|
| yes | unset | Use the declaration (the new normal path); the clone URL derives its credential from the work-repo URL. |
| yes | equal (normalized) | The **env value wins, silently** — it supplies authentication for the same source; the retained container value is clean after the credential moves to its session file. |
| yes | different | **Interactive** (stdin is a TTY): a stop-and-ask prompt naming both values (credential-scrubbed), you pick one. **Headless**: exit 2 before any auxiliary clone, with an error naming both scrubbed values and the fix. |
| no | set | Use the env value, with a one-line note that no declaration exists. |
| no | unset | **Silent legacy mode** — behavior identical to a setup without `sources.yaml`. No per-session warning. |

Equality is decided on normalized URLs (credentials stripped, trailing `.git` and slash dropped, host lowercased, default ports removed, SSH forms canonicalized), so cosmetic differences never count as a mismatch. Non-default ports are **kept** by that comparison — `host:2222/x` and `host:9999/x` can be genuinely different repos — with one addition: an env value that matches the URL lmer would *derive* from the declaration counts as equal too. That is what makes the `equal (normalized)` row fire for a work repo on a custom SSH port, where the env var holds the working `ssh://git@host:2222/...` form while the declaration names the clean `https://host/...` one. Only the rewrite the derivation itself performs is folded in; any other port difference is still a mismatch.

#### No secrets, ever

The work repo is shared, so declarations never contain tokens. Host-resolved clone credentials move into mode-`0600` session files immediately before Git runs; clone argv and retained container URL variables are clean, remotes show clean URLs, and repository config contains only non-secret helper references. Password-style and username-only HTTPS userinfo both cross this boundary; bare SSH forms — `git@host:path` and `ssh://git@host/path` — are protocol userinfo and remain unchanged. Existing operator-owned `--checkout` and service-mode bind mounts receive no repository-local helper or remote rewrite. Credential detection for shared declarations is unchanged: a URL whose userinfo carries a password/token component — `https://user:secret@host/...`, `https://oauth2:<token>@host/...` — is a refuse-start validation **error** telling the operator to strip it. Every place a declared or env URL is rendered (the mismatch prompt, the headless error, `lmer --show-env`, log lines) shows it credential-scrubbed.

Detection and scrubbing both cover secrets containing a `/` (the base64 alphabet has one), even though git itself will not clone such a URL unless the `/` is percent-encoded — the point is that the secret is refused and never printed, not that the URL works. The trade-off is a deliberate over-scrub in one exotic shape: a URL with **both** a non-default port and an `@` in its path (`https://host:8443/a/repo@v1.git`) is redacted as if the port were a secret. Redaction's rule is to over-scrub rather than risk a leak.

One shape has no single right reading and is **refused as unreadable** rather than guessed at: a URL with **no scheme** whose `@` comes after a `/` — `a:b/c@d`. `user:se/cret@host/org/x.git` (a secret containing `/`) and `host:org/re@po.git` (an scp-form path containing `@`) are the same string shape, so any rule that reads one correctly misreads the other. The refusal names both readings, so whichever one you meant, the fix is in the message: strip the credential, or write the scheme form (`https://host/org/re@po.git`), which parses unambiguously. Redaction is regex-based and independent of that parse, so such a URL is still scrubbed wherever it is printed.

#### Backward compatibility (silent legacy)

Backward compatibility is absolute. An **absent `sources.yaml`** means the resolution matrix never engages — zero new output, zero behavior change. A **present file with a source key absent** is likewise silent legacy for that source: declarations are opt-in per source. Visibility comes from the `lmer --show-env` origin display (`declared` / `env-match` / `env-override` / `env-only` / `unset-fallback` — `env-match` is the normalized-equal row, where the env value is the credentialed form of the declaration rather than an override), the container-side resolution banner, and the in-container doctor check — not from per-session nagging.

On the host side, `--show-env` reads the declaration from the local clone cache, so it also distinguishes *no declaration* from *no cache*: a warm mirror whose work repo carries no `sources.yaml` renders `declared: none (no sources.yaml in the work repo)`, while `declared: unknown (work repo not cached)` means the mirror itself is cold or unusable and says nothing about whether declarations exist.

#### Known trade-off: declared-only sources are not clone-cache accelerated

The clone-cache updater (see `LMER_CLONE_CACHE`) warms mirrors for the repos named by `LMER_TASKDEF_REPO` / `LMER_NAPKIN_REPO`. A source configured **only** in `_lmer.yaml sources:` or `sources.yaml` is not among them: the declaration is authoritative container-side, and host-side it is knowable only through the same best-effort (possibly stale) cache read `--show-env` labels as such. A source you migrate from the env var to a declaration therefore loses warm-mirror acceleration and is cloned directly every session. Correctness is unaffected — this is exactly the cold-cache path lmer used before the cache existed — but if clone time matters for a large taskdef repo, keeping the env var set alongside the declaration (the normalized-equal `env-match` row, which is silent and non-conflicting) keeps the mirror warm.

#### `bin/doctor`

Inside the container, `bin/doctor`'s `🔗 Declared Sources` section reports on the declaration, including which tier each source came from (manifest or `sources.yaml`): schema validity, reachability of each declared source (`git ls-remote` with a disposable copy of the work-repo session credential attached through process-scoped Git config), whether the declared `ref` exists on the remote, and whether the cloned taskdef repo's `taskdef.yaml` schema is supported. The live credential remains unchanged in its mode-`0600` file even when Git approves or rejects the probe credential; the probe's argv and URL are clean. Every finding is a **warning** — a broken declaration never flips doctor's exit code. The underlying helper CLI (`python3 -m lmer_cli.container.sources doctor --json`) reads `${LMER_WORK_REPO_PATH:-/work}/sources.yaml` by default; pass `--path` to point it elsewhere.

### Work-Repo Claude Assets

The work repository can contribute Claude Code slash commands, skills, subagent definitions, output styles, and a limited slice of `settings.json` to every session that uses it. This is the supported way to ship project-specific automation, runbooks, or pre-authorized tool patterns across all developers who share the work repo.

Layout (relative to the work-repo root, i.e. `/work/agent-files/claude/` inside the container):

```
agent-files/claude/
├── commands/
│   └── deploy.md            # Available as /deploy in the session
├── skills/
│   └── runbook-xyz/
│       └── SKILL.md         # Auto-discovered Claude Code skill
├── agents/
│   └── reviewer.md          # Subagent definition (*.md only)
├── output-styles/
│   └── terse.md             # Selectable Claude Code output style (*.md only)
└── settings.json            # Only permissions.allow is merged
```

At container start, `claude-runner.sh` does the following:

- Symlinks every entry under `agent-files/claude/commands/` into `~/.claude/commands/` so the files are visible to Claude Code's slash-command loader.
- Symlinks every skill directory under `agent-files/claude/skills/` into `~/.claude/skills/` so Claude Code's skill discovery picks them up.
- Symlinks every entry under `agent-files/claude/agents/` into `~/.claude/agents/`, where Claude Code discovers subagent definitions. (`LMER_DISPATCH_<LANE>` may then replace a linked lane definition with a rendered copy carrying the configured model/effort — see the `LMER_DISPATCH_*` entry under [LMER-Specific Environment Variables](#lmer-specific-environment-variables).)
- Symlinks every entry under `agent-files/claude/output-styles/` into `~/.claude/output-styles/`, where Claude Code discovers output styles.
- If `agent-files/claude/settings.json` exists, merges its `permissions.allow` array into `~/.claude/settings.json` (deduplicated). No other keys are honored — work-repo `settings.json` cannot, for example, add a `deny` entry, change the status-line command, or select an output style, so a misconfigured work repo cannot weaken protections that live in the global settings.

Both sources (lmer global tree at `/Agents/global/agent-files/claude/`, plus the work repo) are overlaid, with work-repo entries overriding global ones on name collision. Per Claude Code's skill loader, changes to skills under `~/.claude/skills/` take effect immediately within the running session — adding a new file in the work repo and re-syncing does not require a container restart.

Two properties of the loaders are worth knowing when you author these files (checked against Claude Code 2.1.221):

- **Only `*.md` files are loaded** from `agents/` and `output-styles/`, while the runner links *every* entry it finds. A `terse.markdown` or `terse.md.j2` is linked and then silently ignored; subdirectories are descended into, so `output-styles/team/terse.md` does load.
- **Overriding requires reusing the filename.** The runner's shadowing is by filename, but a file identifies itself by its frontmatter `name`. A work-repo `output-styles/team.md` with `name: lmer` therefore does not replace a global `output-styles/lmer.md` — both are linked and both load. Keep `name` equal to the filename stem. The two loaders differ on what happens when it is absent: a **style** falls back to the filename stem, so omitting `name` is safe there, while a **subagent definition without a `name` is dropped and nothing is logged** — the agent is simply not there. Always give an agent def a `name`.

#### Output styles: shipping one and selecting one are separate

An output style replaces Claude Code's built-in software-engineering system prompt for the main conversation (unless the style sets `keep-coding-instructions: true`), and it does **not** reach subagents — the `adversarial-reviewer`, `coder`, `explorer` and other agent definitions run their own prompts either way. Styles are also Claude-only: codex and pi have no equivalent, so a behavior every harness must follow belongs in the taskdef prompt rather than in a style.

Delivering the file is what the layout above does. *Selecting* it is the `outputStyle` settings key, and not every source that can ship a style can also select one:

| Source | Ships a style file | Can set `outputStyle` |
|---|:---:|:---:|
| lmer global tree (`agent-files/claude/`) | ✅ | ✅ — its `settings.json` becomes `~/.claude/settings.json` (symlinked normally; in danger zone the entrypoint copies it and replaces only the `permissions` object, so other keys survive) |
| Work repo (`/work/agent-files/claude/`) | ✅ | ❌ — only `permissions.allow` is merged from a work-repo `settings.json` |
| `LMER_CLAUDE_OUTPUT_STYLE` (host environment) | ❌ | ✅ — written into the effective settings.json at session start, after every merge (#257) |

So a work repo can put a style in front of every session that uses it, but it can never *automatically* activate one — that stays with the lmer global tree and with `LMER_CLAUDE_OUTPUT_STYLE`, which is the host operator's own launch-time selector rather than something a repository can set. This is deliberate (#252): a shared work repo replacing the main agent's system prompt is a much larger lever than the permission grants that merge is limited to. A shipped style is still offered in the `/config` picker, and the effective `~/.claude/settings.json` is a writable regular file after the merge, so a person in the session can always select a style by hand; what the boundary rules out is a work repo doing it unattended.

`claude-runner.sh` has a third branch that merges `~/.claude/settings.local.json` into the effective settings, which would carry an `outputStyle`. The merge itself works (its `jq` filter was fixed in #251), but it is not a delivery path: **nothing mounts a host file to that container path today**, and the work-repo tree cannot supply one either — the agent-files loop links only `commands/`, `skills/`, `agents/` and `output-styles/`. The branch runs only for a file something already placed inside the container at `/home/developer/.claude/settings.local.json` (or wherever `LMER_SETTINGS_LOCAL_FILE` points) — an explicit `--mount-file`/`LMER_MOUNT_FILES` bind at that path, a taskdef step, or a future mount.

### Tasks

LMER uses task-based workflows. Tasks are discovered from (in precedence order) the work-repo (project-scoped, then global), `LMER_TASKDEF_PATHS` (colon-separated), and the built-in `taskdef/` directory. The only built-in task is:
- `chat` - Interactive chat session

Additional task types can be supplied via the work-repo or `LMER_TASKDEF_PATHS` — see [TASKDEFS.md](TASKDEFS.md) for the format and discovery rules.

A task is any subdirectory containing an `instructions.txt` file. For example, a minimal chat task:

```
my-tasks/
└── chat/
    └── instructions.txt
```

Where `instructions.txt` contains Jinja2-templated instructions:

```
You are chatting with the user about {{ LMER_REPO_URL }}.

The current work mode is `{{ work_mode }}`.
```

Set `LMER_TASKDEF_PATHS=/path/to/my-tasks` to make your tasks available.

### Basic Usage

**Syntax**: `lmer <task> [<target>...] [options]`

- `<task>` is a required positional argument specifying the task type (e.g., `chat`, or any task discovered via `LMER_TASKDEF_PATHS`)
- `<target>` is an optional repo URL, local git path, or PR/MR/issue URL. Multiple targets can be specified.
  - **First target (primary)**: Sets environment variables and is cloned into `/workspace`
  - **Additional targets (secondary)**: Cloned into subdirectories (e.g., `/workspace/mr-123`) but do not override environment variables
- If no target is provided, the CLI will try to infer from the current directory's git remote.
- When providing a local git path, lmer extracts the remote URL instead of using `file://` protocol.
- PR/MR/issue URLs (e.g., `https://github.com/org/repo/pull/123`) are automatically converted to their base repository URLs. Newer GitLab installs that serve issues under `/-/work_items/<id>` are also recognized and treated the same as the older `/-/issues/<id>` form.
- A document URL (a file, tree or wiki page inside a repository) is task context: its repository is derived from the URL, so `lmer chat <doc-url>` clones that repository and records the document as the target. `lmer chat --repo <url>` with no positional is the plain project session.
- `work setup-workspace` exports the raw repository URL as `LMER_TASK_TARGET`, so a run it opens mid-session files under the bare taskdef rather than a work-item slug.

**Default behavior**: Without `--exec`, lmer runs `claude-runner` which starts an interactive Claude Code session.

### Starting Your Task

**Important**: Once inside the container and Claude Code is started, you **must** manually start the task via the `/start` command. The task context is automatically set based on the task you specified when launching lmer (e.g., `lmer chat <repo>`).

Simply type `/start` in the Claude Code chat interface to begin your task with the appropriate instructions loaded.

#### Work Modes

The `/start` command supports two work modes:

- **`/start`** or **`/start finish`** (default) - Complete the task in one session. Claude will work through the entire task without stopping.

- **`/start phasic`** - Work in phases with explicit stopping points. Claude will:
  - Check the worklog to understand what needs to be done next
  - Use `work goal` to set and track goals for each phase
  - File a report using `work report` at the completion of each phase
  - Stop after completing each phase and yield control back to you for review

**When to use phasic mode:**
- For complex tasks that benefit from iterative review
- When you want to review progress at specific checkpoints
- For long-running tasks where you want to provide feedback between phases
- When working on tasks that have natural phase boundaries

**Example:**
```bash
# Start in default (finish) mode
/start

# Start in phasic mode
/start phasic
```

#### Follow-up Instructions

For cases where a task needs to continue after its initial run (for example, addressing review feedback left on a merge request opened by a previous task run), the task definition can ship a `followup.txt` file alongside its `instructions.txt`. Invoke it with:

```bash
/followup
```

Current Codex releases no longer discover custom prompt files, so neither
`/followup` nor the former `/prompts:followup` spelling works in Codex's own
terminal. There, type this plain-text instruction:

```text
Run bash /Agents/global/hooks/followup.sh now and follow the instructions in its output.
```

A whole `/followup` submitted through lmer's control plane is translated to
that instruction automatically; arguments and line endings are preserved. The
delivery receipt still hashes the original `/followup` bytes.

The `/followup` command loads `followup.txt` from the active task definition directory and renders it with the same Jinja2 context as `/start` (the filtered `LMER_*` context — see [TASKDEFS.md](./TASKDEFS.md)). If a task type does not provide a `followup.txt`, the command exits with an error pointing at where it looked. Task types opt in simply by adding the file — no code change in lmer is required.

```bash
# Remote repo URL with task
lmer chat https://github.com/org/repo.git
lmer chat git@github.com:org/repo.git

# PR/MR/issue URLs are supported (automatically extracts repo URL)
lmer chat https://github.com/org/repo/pull/123
lmer chat https://gitlab.com/group/project/-/merge_requests/456

# Multiple targets: first is primary (sets env vars), others are cloned but don't override env vars
lmer chat https://gitlab.com/group/project/-/merge_requests/756 https://gitlab.com/group/project/-/merge_requests/757
# Primary MR (756) is cloned into /workspace and sets environment variables
# Secondary MR (757) is cloned into /workspace/mr-757 but doesn't override env vars

# Local git repo as source - extracts remote URL automatically
lmer chat /path/to/repo

# Local git repo with multiple remotes - specify which one
lmer chat /path/to/repo --remote origin
lmer chat /path/to/repo --remote github

# Infer from current directory (uses git remote)
cd /path/to/repo
lmer chat

# Exec a shell in the prepared workspace (requires --exec)
lmer chat https://github.com/org/repo.git --exec -- bash

# Everything after `--` is the command; one quoted token is a bash -lc command line
lmer --no-task --exec -- 'python -c "import pytest" && echo PYTEST_OK'

# Skip clone, just get a shell for debugging (no repo required)
lmer --no-task --no-clone --exec -- bash

# Run without a task (exec mode only)
lmer --no-task https://github.com/org/repo.git --exec -- bash

# Run as root (uid:gid 0:0) when needed
lmer chat https://github.com/org/repo.git --user 0:0 --exec -- bash

# Match host UID:GID for SSH agent permissions
lmer chat https://github.com/org/repo.git --match-uid --exec -- bash

# Checkout a specific branch or ref
lmer chat https://github.com/org/repo.git --branch feature/x
lmer chat https://github.com/org/repo.git --ref v1.2.3

# Enable verbose output
lmer chat https://github.com/org/repo.git --verbose
```

### Talking to the world from a session: `lmer-signal`

Every session the platform spawns, and every session with a Slack or matrix thread target, has a **bus** kept by its supervisor ([COMMS.md](./COMMS.md)). Inside the container the agent's one command to it is `lmer-signal`:

```bash
lmer-signal "pushed MR !300 for review"                  # a milestone (the historical spelling)
lmer-signal note "running the suite"                     # quiet bus/platform progress
lmer-signal post "here is the result"                    # a message to the humans
lmer-signal ask "which branch?" --option main --option prep-release   # blocks; first answer from any channel on stdout
lmer-signal wait 000003 / lmer-signal close 000003       # resume a wait / withdraw a question
lmer-signal list [--open] [--json]                       # the conversation so far, every channel included
lmer-signal end-session "thanks, signing off"            # say goodbye and end the session, freeing its slot
lmer-signal read <thread permalink> [--limit N] [--json]  # read a thread this session is NOT connected to
lmer-signal post --thread <thread permalink> "<text>"     # post once into such a thread
```

Conversational messages, questions, and milestones reach every connected party — the chat pane, Ratchet, a Slack thread, a matrix thread. Quiet `note` records stay on the bus/platform and do not appear in Slack or Matrix threads. Whatever any connected party types arrives in the harness as a turn tagged with its source. Exit codes are the ask channel's: `0`, `1` error, `2` waited and no answer yet, `3` no channel. `--attach PATH` on `note`/`post`/`ask` copies a file into the session's upload store and names it on the record. `end-session` is the channel-neutral name for what `lmer-slack end-session` does, and works the same in a matrix-connected or terminal session: the goodbye goes on the bus, and the shutdown happens whether or not anyone was listening. `lmer-ask` and `lmer-slack post` forward to this command for one release.

`read` and `post --thread` reach a Slack or matrix thread this session has no connection to — a discussion it was pointed at, or a thread it owes one result. Nothing is connected, nothing starts listening, and a thread another run holds can still be read and posted into. The work is done on the **host**, where the tokens are: a post carries the run's own label, composed there, and is also recorded on this session's bus with `meta.thread`. Exit `3` means no host side is attached to do it, `1` a refusal it names (a channel the bot cannot see, an encrypted room without `LMER_MATRIX_BRIDGE_URL`, a missing `SLACK_BOT_TOKEN`) — and a `post --thread` whose delivery landed but whose record on this session's own conversation failed exits `1` saying so, because that is the one failure an agent must not retry. The platform has the same two verbs for the UI and Ratchet — `lmer-ctl thread read|post <permalink>` over `GET`/`POST /api/comms/thread` — where the post is attributed to the calling credential instead of to a run. See [COMMS.md](./COMMS.md) §12.

An answer is held for the process that asked for it: `ask` claims it as it posts the question and `wait` claims before it looks, so an answer arriving in the gap between two polls still comes back on stdout rather than being typed into the harness under you. If the command is killed mid-wait — a harness's own command timeout is the ordinary case — the claim lapses and the supervisor types the answer into the session instead, so it is never lost with the process.

### Slack Thread Chat

`lmer chat` can conduct the conversation over a Slack thread instead of the interactive terminal. Pass a Slack thread permalink as an additional target:

```bash
lmer chat https://github.com/org/repo.git "https://myworkspace.slack.com/archives/C0123456789/p1700000000123456"
```

The repository target is optional — a Slack thread permalink can be the only target:

```bash
lmer chat "https://myworkspace.slack.com/archives/C0123456789/p1700000000123456"
```

When no repository target is given, lmer first tries to infer a repo from the current directory's git origin (as usual); if the current directory is not a git repository, the session starts without a repository — the container skips the workspace clone (signalled via `LMER_NO_REPO=1`) and the chat task is the Slack conversation itself. This repo-less fallback is supported for the `chat` task only; every other task assumes code in `/workspace` and fails fast with an error if a Slack thread is its sole target outside a git checkout.

#### Per-request targets with `--repo-url`

`--repo-url URL` names the repository to clone separately from the target, so the positional target is only the task's target: what `$LMER_TASK_TARGET` carries and what the run slug derives from. A bare word is never probed as a local checkout; a target spelled as a path (`/x`, `./x`, `../x`) or a repository URL is refused as `two repositories named`. This is how a thread-driven taskdef other than `chat` gets one run per request:

```bash
# The thread is the target and is connected as usual; slug: triage-p1700000000123456
lmer triage "https://myworkspace.slack.com/archives/C0123456789/p1700000000123456" \
  --repo-url https://git.example.com/group/project
# A label is the target; slug: triage-request-123
lmer triage request-123 --repo-url https://git.example.com/group/project
```

Put the task and every target before the options. Outside `--exec`, lmer refuses a bare word after an option rather than ignore it. A word after an unknown flag, or after `--`, is still not read as a target. With an issue or MR URL as the target, `--repo-url` replaces the repository derived from it and the target keeps its own slug. `--repo-url` must be a URL, and it is refused beside `--repo` (`two repositories named`): `--repo` names the repository while the target still goes through the classifier, whereas `--repo-url` also keeps the positional as the task's target, a thread included. Without it a label is classified like any other positional (a missing non-URL path is a work item, so it needs the cwd's git origin), and a non-`chat` task with only a thread target is refused with a message naming `--repo-url`. With an MR target, `GITLAB_MR_*` still come from the MR, so name the MR's own repository. On the platform, `lmer-ctl spawn TASK TARGET --repo-url URL` passes the URL through as this flag when the target is a thread permalink for a task without repo-less mode, or a target that is not a URL, is not spelled as a path (absolute, `./`, `../`, `~`), and does not resolve to an existing path in the daemon's working directory. Such a thread target is also connected the way `--target-thread` connects one. Every other target keeps the argv it always had, including `chat` threads and `~/` paths. A target starting with `/` or `.` is refused before any flag is emitted, because the platform has no filesystem to resolve it against (§6.5). The platform's `repo_url` is also the recorded repo that resume and answer pass back. HTTP(S) userinfo is dropped from the flag, and a `repo_url` whose secret survives that (any non-HTTP one included) is refused.

To get the permalink, hover the thread's first message in Slack and choose **"Copy link"**.

lmer parses the permalink into a channel ID and thread timestamp and injects them into the container as `LMER_SLACK_CHANNEL` / `LMER_SLACK_THREAD_TS` / `LMER_SLACK_PERMALINK`, with `LMER_CHAT_CHANNEL=slack`. The conversation itself runs over the **session bus** ([COMMS.md](./COMMS.md)): a Slack thread target turns the supervisor control plane on, and a **connector child** supervised by the host `lmer` process mirrors the thread onto the bus in both directions — every message a human writes in the thread reaches the agent as a turn tagged `[slack · <name>]`, and the agent's conversational messages, questions, and milestones land in the thread. Quiet `lmer-signal note` records remain on the bus/platform. `SLACK_BOT_TOKEN` is required on the host and **never enters the container**. Inside the container the agent's command is `lmer-signal`:

- `lmer-signal post` — post a reply into the thread (and every other connected channel). Prefer `--message-file PATH` or `--stdin` over a positional `lmer-signal post "<text>"` for any free-form text: a command-line argument is processed by the shell first, so backticks (common in Slack inline code), `$`, and quotes get expanded/mangled before they reach Slack, with no error. `--message-file`/`--stdin` post the body verbatim. (`-` is an alias for `--stdin`.)
- `lmer-signal ask` — ask a question; it appears in the thread with numbered options and the first answer from any channel is printed on stdout.
- `lmer-signal list` — the conversation so far, every channel included.
- `lmer-slack post` still works for one release and forwards to `lmer-signal post`; `lmer-slack history`/`watch`/`poll` are no longer needed because inbound messages are delivered as turns, and without a Slack token in the container they say so and exit 0.
- `lmer-slack end-session` — end this chat session when the human signals the conversation is over. It optionally posts a goodbye (same `--message-file` / `--stdin` / positional body rules as `post`; omit it to leave silently), then asks the in-container supervisor (`LMER_SUPERVISOR_PID`) to quit Claude cleanly via `SIGUSR1`. The clean exit makes the `lmer chat` process exit 0, which the host orchestrator's reaper treats as a deliberate sign-off and frees the session slot immediately — instead of holding it until the idle timeout. Exit 0 on success; exit 3 when there is no supervisor to signal (e.g. `LMER_DISABLE_SUPERVISOR=1`), in which case the session ends only on the idle timeout.

In a chat-bridged session the terminal is a separate channel from the thread: replies the agent composes as ordinary assistant text land in the (normally unattended) terminal, not in the thread, so the human sees nothing. To backstop this, a Claude Code `Stop` hook (`hooks/slack_reply_guard.py`, wired in `agent-files/claude/settings.json`) fires at the end of each turn when `LMER_CHAT_CHANNEL` (or the older `LMER_SLACK_CHANNEL`) is set: if the turn produced a substantive reply but has no producer-owned delivery record from `lmer-signal post` (or `ask`/`dm`, `lmer-slack post`, or `lmer-ctl thread post`), it re-prompts the agent to post it. The check reads only the turn that is ending: a turn with a local delivery record for its own session and tool call is routed whatever prose surrounds it, so acknowledge-then-work and post-then-closing-line do not trip it; a turn that wrote nothing may end with an empty response rather than a filler line (#488); it nudges at most once per turn and is a no-op (and fails open) outside chat-bridged sessions and in `spawn-harness` children (`LMER_FANOUT_CHILD`, #323). `docs/COMMS.md` §4 has the turn table.

#### Creating the Slack app and obtaining tokens

1. Go to **https://api.slack.com/apps** → **"Create New App"** → **"From scratch"**. Enter a name (e.g. "lmer") and select your workspace.
2. In the left sidebar, go to **"OAuth & Permissions"** → **"Scopes" → "Bot Token Scopes"** and add:
   - `chat:write` — send messages
   - `reactions:write` — acknowledge accepted human messages with a delayed receipt reaction
   - `channels:history` — read public channel messages
   - `groups:history` — read private channel messages (if you want to chat in private channels)
   - `im:history` / `mpim:history` — read DM / group-DM messages (only if you want to use threads there)
   - `app_mentions:read` — receive @bot mentions (**required for `lmer-slack-listener`**; not needed for the direct `lmer chat <permalink>` flow)
   - `im:write` — open a direct message with a user (**required for `lmer-signal dm`**; without it every DM fails at `conversations.open`, whatever the allow list says)
   - `users:read` — confirm an inbound DM, channel-mention or thread-mention sender's handle when `LMER_SLACK_DM_ALLOWED_USERS` lists handles, and look up outbound DM recipients named by handle (exact user-ID entries need neither lookup)
   - `files:read` — download a file someone posts in a thread into the session's upload store, live in a connected thread or on `lmer-signal read`. Without it the message still arrives, and each file becomes a line saying it was not copied in: on a connected thread the line names this scope, and on `lmer-signal read` it gives Slack's answer (an HTTP status, or a web page instead of the file)
   - `files:write` — upload a run's `lmer-signal post --attach` files into the thread. Without it the text still posts and each file is replaced by `📎 <name> withheld: the Slack app lacks the files:write scope`
   - `channels:read` **and** `groups:read` — *optional*, and only as a pair: they map a project's mention channel by `#name`. lmer lists public and private channels in one `conversations.list` call, so the lookup needs both scopes, whichever kind the channel is. A channel ID or a link to the channel needs neither ([PROJECTS.md](./PROJECTS.md))

   Adding a scope to an app that is already installed needs a **re-install** (step 3) before it takes effect.
3. Go back to **"OAuth & Permissions"**, click **"Install to Workspace"**, and approve. Copy the **"Bot User OAuth Token"** (starts with `xoxb-`) and set it in your `.env` file:

   ```bash
   SLACK_BOT_TOKEN=xoxb-...
   ```

4. *(Required for daemon assistant ingress or the legacy listener)* `SLACK_APP_TOKEN` (starts with `xapp-`): under **"Socket Mode"**, enable Socket Mode and generate an App-Level Token with the `connections:write` scope, then set `SLACK_APP_TOKEN=xapp-...` in your `.env`. The direct `lmer chat <permalink>` thread-chat flow does **not** need it.
5. Invite the bot to the channel containing the thread (`/invite @lmer` in the channel). Without membership, Slack API calls fail with `not_in_channel`.

**Opening a new thread** (`lmer-ctl threads open`, `lmer-signal thread open`, the control UI's thread prompt — [docs/COMMS.md](./COMMS.md) §9) needs **no scope beyond `chat:write` to post the root**: the root message is one `chat.postMessage` with no `thread_ts`, and the permalink for the thread it starts is composed from `auth.test`, which requires no scope at all. **Connecting the run to it then reads the thread**, which takes the history scope for that conversation — `channels:history` for a public channel, `groups:history` for a private one (optional above, and only optional if you never use private channels). Without it the thread is still opened and the run still connected — deliberately, because a record you can disconnect beats a root message with nothing behind it — but **the connector's read failure is reported in its log and supervisor status**. The loop retries; persistent failures end that child and its owner replaces it. Recovery-blocked sends require the explicit procedure in [CONNECTOR-RECOVERY.md](CONNECTOR-RECOVERY.md). Membership is the requirement, not a scope — lmer invites the bot nowhere, so a channel it is not in is refused with Slack's own `not_in_channel` and the invite hint.

**One scope must be absent, though: `chat:write.public`.** It grants posting into every public channel in the workspace, which is exactly what makes `not_in_channel` — lmer's only evidence that a channel is off limits — stop firing, so an app carrying it could post a run's root message into a channel nobody invited the bot to. Opening a thread therefore refuses such an app by name, reading the token's granted scopes from the `x-oauth-scopes` header of the `auth.test` it already makes; remove the scope from the app's **Bot Token Scopes** and re-install. (A stripped header is treated as "not known", not as "granted". Verifying membership directly instead would need `channels:read` for `conversations.info`, which this check deliberately does not rely on: that scope is optional, granted only for mapping a mention channel by name.)

#### Spawning sessions automatically (`lmer-slack-listener`)

This is the **legacy** per-mention chat-session launcher. For assistant routing,
use [daemon ingress](PLATFORM-QUICKSTART.md#assistant-mentions-and-dm-replies)
and stop this standalone process. The daemon never uses its spawn behavior.

The flow above attaches a session to one thread you already have a permalink for. `lmer-slack-listener` automates that: it is a long-lived **host** process that listens for Slack events and spawns an `lmer chat <thread-permalink>` session whenever the bot is mentioned or DMed. The connector child supervised by that spawned `lmer` process carries the conversation — the listener never relays conversation content, it only spawns and tracks sessions.

##### Quickstart

Prerequisite: a host where plain `lmer chat <repo>` already works (lmer CLI on `PATH`, a container runtime, model + git auth) and a Slack app with Socket Mode and the scopes/events listed under [Slack app setup](#slack-app-setup-for-the-listener) below.

1. **Install the command on the host** (it runs on the host, so the package must be installed there, not just in the image):

   ```bash
   uv tool install lmer
   # or, from a local checkout: uv tool install -e lmer --from .
   lmer-slack-listener --help   # confirm it's on PATH
   ```

2. **Provide the tokens.** The listener reads `.env` the same way the main `lmer` CLI does — the current directory's `.env`, then `~/.lmer/.env`, with already-exported environment variables winning. Put both tokens in whichever you prefer:

   ```bash
   # ~/.lmer/.env  (shared with the rest of lmer) — or a .env in your run dir
   SLACK_BOT_TOKEN=xoxb-...
   SLACK_APP_TOKEN=xapp-...
   ```

   Everything `lmer` itself needs (model auth, `LMER_IMAGE`, `GITLAB_TOKEN`/`GITLAB_TOKEN_<host>`, …) must be visible to the listener — spawned sessions inherit its full environment. Note, though, that inheriting a variable only gets it into the spawned `lmer` **process**; for it to reach **inside the chat container** lmer must forward it, which it does for variables it loads from a `.env` file. The listener spawns from a scratch working directory with no `.env`, so put deployment variables (git tokens, `LMER_*` settings, …) in `~/.lmer/.env` (always loaded) **or** point `--lmer-env-file` / `LMER_SLACK_CHAT_ENV_FILE` at the `.env` that holds them so they are forwarded into each session (issue #75).

3. **Run it** (foreground; `Ctrl-C` stops it and shuts down live sessions gracefully):

   ```bash
   lmer-slack-listener --log-level DEBUG
   ```

4. **Drive it from Slack.** Invite the bot to a channel (`/invite @your-bot`), then `@`-mention it (or DM it). You should see `lmer_session_spawned` in the logs and a *"Connecting a session to this thread… ⏳"* reply; the **first reply takes ~a minute** (container boot). Reply in the thread to continue.

5. **Watch a session** (each gets a PTY transcript):

   ```bash
   tail -f /tmp/lmer-slack-chat-sessions/logs/<channel>-<thread_ts>.log
   ```

While testing, `LMER_SLACK_CHAT_MAX_SESSIONS=2` and a shorter `LMER_SLACK_CHAT_IDLE_TIMEOUT_MINUTES` make limits and idle-disconnect easy to observe.

Behavior:

- **Mention outside a thread** — the mention message becomes a new thread's parent and a session is attached to it. **Mention inside a thread** — a session is attached only if none is already connected (a live session sees the message through its own polling). **DMs** — a non-bot DM connects a session the same way; one session runs per DM conversation (a new top-level DM while one is live is pointed back at the active thread).
- **One lmer per thread, even for sessions the listener didn't spawn.** The listener won't connect a second lmer to a thread that already has one — including a session you started yourself with `lmer chat <permalink>` from a shell. Every host-side `lmer chat` session attached to a Slack thread records its attachment in a small registry under `~/.lmer/slack-sessions/` (keyed by channel + thread_ts) and clears it on exit; before spawning, the listener checks that registry and stays silent when a live session is already attached. A stale entry left by an unclean death is detected via the recorded process PID and ignored, so a crash never permanently blocks a thread. This relies on the manual session running on the **same host** as the listener (the shared state dir), which is the normal arrangement since both need the same `lmer` CLI and container runtime.
- Thread messages and new activity on the owning session bus, including quiet notes, reset the listener-owned session's idle timer. Empty connector polls and replayed history do not. After `LMER_SLACK_CHAT_IDLE_TIMEOUT_MINUTES` without activity the session is disconnected and a reconnect hint is posted; mentioning the bot again spawns a fresh session that reads the thread history. A crashed session posts the same hint; a clean sign-off leaves quietly. When the human signals the conversation is over, the agent can also end the session itself with `lmer-slack end-session` (typically after a goodbye), freeing the slot immediately rather than holding it until the idle timeout.
- At most `LMER_SLACK_CHAT_MAX_SESSIONS` sessions run at once. DM access can be restricted with `LMER_SLACK_DM_ALLOWED_USERS`. See [Environment Variables](#environment-variables) for the full `LMER_SLACK_CHAT_*` / `LMER_SLACK_DM_ALLOWED_USERS` set.

It must run **on a host** (not inside a container): lmer launches a container per session, so the listener has to sit alongside those containers, not within one. Spawned `lmer` processes inherit the listener's full environment, so any lmer configuration (`LMER_IMAGE`, git tokens, model API keys, `SLACK_BOT_TOKEN`, ...) in the listener's `.env` reaches them automatically — the Slack token stays in that host process, where the connector uses it.

##### Service-mode presets (`$preset:<name>`)

By default every spawned session is a generic, repo-less `lmer chat`. **Startup presets** let the operator pre-define named startup configurations that a Slack user can opt into — for example to start a session in **service mode** (`--service` + `--checkout`) against a specific running stack — without ever exposing raw paths or flags to Slack. The user picks a configuration *by name*; the operator controls what each name maps to.

The preset system (the `LMER_PRESETS_FILE` JSON file, field reference, validation rules, and trust model) is shared with direct CLI invocations and documented in [docs/PRESETS.md](./PRESETS.md). Slack-specific behavior:

- A user selects a preset with a `$preset:<name>` token anywhere in the message that **starts** the session:

  ```
  @lmer-bot $preset:my_service can you check why the worker queue is backed up?
  ```

  The listener then spawns, e.g., `lmer chat <permalink> --checkout /srv/my-service --service mysvc --ports 2` with the preset's `env` in its environment, and the connecting ack names the applied preset.
- **The preset wins** on env conflicts: its `env` is merged over the listener's inherited environment, and its `args` are appended verbatim to the spawned `lmer chat <permalink>` command. (The CLI preserves explicit exports and flags above presets; see [Merge semantics per consumer](./PRESETS.md#merge-semantics-per-consumer).)
- **Unknown name** → the listener rejects it with a thread reply listing the available presets and does not spawn.
- **Already-connected thread** → the token is moot (the live session handles the new message), so a `$preset:` token only takes effect on the message that *starts* a session.
- **The token is not the only selector.** `LMER_CHAT_PRESET` (or `LMER_PRESET`) in the *listener's own* environment applies a preset to every session it spawns — a supported listener-wide default, since each session is an `lmer chat` invocation inheriting that environment. A `$preset:` token **displaces** the default entirely rather than stacking with it, and the ack names whichever preset is in effect. Full behavior, precedence, and the undefined-default warning: [The listener-wide default in docs/PRESETS.md](./PRESETS.md#the-listener-wide-default-lmer_chat_preset).

##### Slack app setup for the listener

The listener needs more Slack setup than the direct thread-chat flow. In addition to the steps above:

- **Socket Mode** enabled with an `SLACK_APP_TOKEN` (App-Level Token, scope `connections:write`).
- **Bot Token Scopes** (under **"OAuth & Permissions"**): `app_mentions:read` (receive mentions), `chat:write` (post acks and reconnect notices), `channels:history` / `groups:history` (read public / private thread messages), and `im:history` (DM conversations). Re-install the app after adding scopes.
- **Event Subscriptions** (under **"Event Subscriptions" → "Subscribe to bot events"**):
  - `app_mention` — bot mentions that start or reconnect a session
  - `message.im` — DM conversations
  - `message.channels` / `message.groups` — thread activity in public / private channels, which resets the idle timer for connected sessions

The same `SLACK_BOT_TOKEN` serves the connector in each spawned `lmer` process, so its history scopes also cover the thread reads; it is not forwarded into the container. The bot must be a member of any channel it is used in (`/invite @your-bot`), or Slack calls fail with `not_in_channel`.

### Matrix Thread Chat

A matrix thread is a session target exactly as a Slack thread is (issue #407): pass a `matrix.to` or Element permalink to the thread's root message, alone or beside a repository target:

```bash
lmer chat "https://matrix.to/#/!roomid:example.org/\$eventid?via=example.org"
```

The bot account the connector acts as is configured on the **host** and never enters the container:

```bash
# ~/.lmer/.env
LMER_MATRIX_HOMESERVER=https://matrix.example.org
LMER_MATRIX_USER_ID=@lmer:example.org
LMER_MATRIX_ACCESS_TOKEN=syt_...
LMER_MATRIX_AUTHENTICATED_MEDIA=1   # only once the homeserver requires auth for media; gates the agent's attachments
```

The container gets `LMER_MATRIX_ROOM_ID` / `LMER_MATRIX_THREAD_EVENT` / `LMER_MATRIX_PERMALINK` and `LMER_CHAT_CHANNEL=matrix` as context; the connector child supervised by the host `lmer` process mirrors the thread onto the session bus in both directions, so a reply in the thread reaches the agent tagged `[matrix · @tester:example.org]` and `lmer-signal post`/`ask` land in the thread. The connector speaks the client-server API. An end-to-end encrypted room works only through `lmer-matrix-bridge`'s device (`LMER_MATRIX_BRIDGE_URL`, acting as the bridge's appservice user; see [MATRIX-CHAT.md](./MATRIX-CHAT.md#encrypted-threads)) and is otherwise refused at connect time by name. Files posted in the thread are downloaded into the session's upload store; the agent's `--attach` uploads only under `LMER_MATRIX_AUTHENTICATED_MEDIA=1`. Standalone: `lmer-matrix-connector --permalink <url>`.

#### Spawning sessions automatically (`lmer-matrix-listener`)

This standalone process is **legacy**. Assistant routing is owned by the
[platform daemon](PLATFORM-QUICKSTART.md#assistant-mentions-and-dm-replies);
stop the listener when switching to daemon ingress.

The mirror of the Slack listener: a long-lived **host** process logged in as the bot account that watches the rooms it is joined to (or `LMER_MATRIX_ROOMS`) and spawns `lmer chat <thread-permalink>` when an **allowlisted** MXID mentions the bot — `m.mentions`, or its MXID / `@localpart` in the body. The message becomes the thread root (or the thread it was posted in is used).

```bash
# ~/.lmer/.env — beside the three account variables above
LMER_MATRIX_ALLOWED_USERS=@tester:example.org,@alice:example.org   # explicit MXIDs; empty means nobody
LMER_MATRIX_ROOMS=!roomid:example.org                            # optional; default: every joined room
lmer-matrix-listener --log-level DEBUG
```

The allowlist is explicit MXIDs only — never a server, a glob or room membership, because the homeserver federates and its identity providers may be open-signup — and an empty list means nobody may start a session (the listener refuses to start). Capacity, per-thread dedup (`~/.lmer/matrix-sessions/`) and the idle reaper are shared with the Slack listener, including its `LMER_SLACK_CHAT_*` tunables. This is not `lmer-matrix-bridge` ([MATRIX-CHAT.md](./MATRIX-CHAT.md)), the fleet appservice; the two coexist.

### Following a session container (`lmer follow`)

`lmer` starts its session container detached, so closing the terminal (or
detaching with Ctrl-] Ctrl-\\) leaves the session running. `lmer follow
<container> [--since <RFC 3339 time>]` attaches to it again, waits for it to
exit, prints the exit code and removes it. `<container>` is the id or the
container's name, `lmer-<run slug>-<suffix>`, which the launch and the detach
notice print. A stopped CLI container is never
removed automatically: follow it, or run `<runtime> rm <container>`. See
[CONTAINER-LIFECYCLE.md](./CONTAINER-LIFECYCLE.md).

### Local work repo (`lmer work-repo init`)

Optional, for setups without a hosted remote. `lmer work-repo init [PATH]` creates a bare work repo on this host (default `~/.lmer/work.git`) for `LMER_WORK_REPO` to point at, and prints the `.env` line to add instead of editing `.env`. `lmer platform run` then serves it to sessions.

- Accepts an absolute path, `~/...` or `file:///...`; refuses a URL, a relative path, `~user/...`, and a path containing `:` or `,`.
- Sets `receive.fsckObjects=true` and `transfer.fsckObjects=true`, so every object a session pushes is checked before the platform accepts it, and `receive.denyNonFastForwards=true`, so no push force-moves a branch (the default branch can't be deleted either; another branch can be deleted and re-created, and a tag moved). The platform's server also forces these on every connection. Removes git's sample hooks and makes the directory mode `0700`.
- Re-running it on an existing bare repo re-applies those settings and keeps its history and your hooks; a non-empty directory that is not a bare repo is refused.

The socket, the trust boundary, limits and migration to a hosted remote: [LOCAL-WORK-REPO.md](./LOCAL-WORK-REPO.md).

### Building the Container Image

`lmer build` builds the container image from the local Containerfile. By default it passes `--pull` to `podman build` to refresh the base image layers.

```bash
# Build image (pulls latest base image layers by default)
lmer build

# Build without refreshing base image layers
lmer build --no-pull

# Delete existing image before building (clean build)
lmer build --force

# Build from a local repo checkout (useful when lmer is installed via pip/uv)
lmer build --local /path/to/agents/global
```

**Options:**
- `--no-pull` — Skip passing `--pull` to `podman build` (don't refresh base image layers). Floating addons pulled from `ghcr.io/lmer2/addons` are always pulled; this flag does not skip that pull
- `--force` — Delete the existing image (or addon images) before building (otherwise the tag is simply overwritten)
- `--local PATH` — Path to a local repo checkout containing `Containerfile` / `Containerfile.addons`. The image is built from this checkout but tagged to match the installed package version so `lmer chat` finds it. When that checkout's `Containerfile.addons` defines `claude` and no `--addon` flag is passed, `--local` also builds `claude` locally (standalone checkouts pull `claude` from `ghcr.io/lmer2/addons/claude:latest`; pass `--addon all` to pre-build/pull every overlay). This also ensures the container user UID/GID matches your host user, avoiding permission issues with bind-mounted directories.
- `--variant <base|dev|browser|all>` — Image stage target(s) to build (default: `base`; env: `LMER_IMAGE_VARIANT`)
- `--addon <name|all>` — Repeatable runtime OCI overlay addon target(s) to build from `Containerfile.addons` or pull from `ghcr.io/lmer2/addons/<name>:latest`
- `--addons-only` — Build or pull only the requested `--addon` / `--update-harness` overlay images without building the container image
- `--update-harness <name|all>` / `--update-claude` — Refresh a harness addon. For a floating addon (`claude`, `codex`, `pi`, `agy`) this re-pulls `ghcr.io/lmer2/addons/<name>:latest`. `lmer2/addons` republishes those images on a nightly schedule, so the newest CLI available is the one from the last nightly build, not the latest upstream release. When the checkout's `Containerfile.addons` defines a local target for the addon, it instead rebuilds that target with the Podman build cache busted for its install layer

**Note:** In developer mode (running from a git checkout), `lmer build` automatically finds the Containerfile. Use `--local` when lmer is installed as a package (via pip/uv) and you need to build from a separate checkout.

**Image tag in developer mode:** the image is tagged `lmer:dev-<hash>`, where the hash covers the declared build inputs (`Containerfile`, `pyproject.toml`, `uv.lock`, `.mcp.json`, the container entry scripts, and the codex requirements manifest — `DEV_IMAGE_BUILD_INPUTS` in `src/lmer_cli/build.py`) rather than the git commit. Source-only commits therefore keep resolving to the existing image, which matters under rootless podman: a new image tag means a new top layer, and the first `--userns=keep-id` run of a new top layer re-chowns the whole rootfs (minutes). Developer mode can do this because session-relevant repo directories are bind-mounted over their baked copies at launch; the image only needs rebuilding when a build input actually changes. Installed and registry modes still tag by package version / commit.

When a build input genuinely changes and the image rebuilds, podman's one-time whole-rootfs UID remap (several minutes) is **pre-warmed**: `lmer build` — and the auto-build/pull a launch does for itself — runs one throwaway `--userns=keep-id` container as soon as the image exists, so the wait lands in the build instead of in the first session start (issue #351). Set `LMER_NO_PREWARM=1` to skip it; the remap then happens lazily at first spawn as it used to. `lmer build` reads `.env` files for these settings just as a launch does, so `LMER_NO_PREWARM`, `LMER_ROOT_USERNS`, `LMER_CONTAINER_USER`, `LMER_PREWARM_TIMEOUT` and `LMER_IMAGE` work from `~/.lmer/.env` and not only from an exported shell variable.

lmer records each remapped image under `~/.lmer/remapped/<image-id>`, and the "may take several minutes" launch notice fires when that marker is absent — so a spawn of an image nothing has remapped yet says so even when a different process built it (issue #384). The one false negative is `podman system reset`, which wipes the image store but not the markers; the next build re-warms and rewrites them. `--root-userns` never prints the notice, because it skips the remap.

### Command-Line Options

- `<target>...` - One or more targets. The first is the primary target (sets environment variables and is cloned into `/workspace`); additional targets are secondary (cloned into subdirectories like `/workspace/mr-123` but don't override environment variables). What a target *is* follows the shared classifier (`work_repo.utils.classify_target`): a checkout path or a bare repository URL is the repository, and the session's target is empty; an issue/MR/PR/commit URL, a branch, a SHA or an `mr-N`/`issue-N` shorthand is the target; a document URL inside a repository is task context, and its repository is derived; a Slack or Matrix thread permalink is claimed by its handler. A positional that names an existing filesystem entry which is not a git checkout — a plain directory or a file — is refused (exit 2), never read as a branch name. Any other URL is refused unless `--repo` names the repository, and a work-item/reference URL that derives no repository (for example `https://gitlab.com/-/issues/1`) is refused rather than silently cloning the cwd origin; the cwd-origin fallback applies only to a non-URL branch, SHA or shorthand.
- `--repo <url-or-path>` - An explicit repository for this launch (URL or local path). It beats a repository derived from a work-item, reference or thread target, so `lmer chat --repo <url>` with no positional is the plain project session, launched from anywhere. The value must itself be a repository: a path resolves like a positional (its git origin and host path, honouring `--remote`) and must be a checkout, and a URL must be classified `repository` — a work-item, reference or `other` URL is refused, as is a path that names no existing checkout. The URL is injected with the GitLab token when available. Refused as `two repositories named` beside a repository-class positional, and also beside `--checkout`, `LMER_NO_REPO`, `--no-clone` or `--no-task`. Nothing new reaches the container.
- `--exec` - Run an arbitrary command in the container instead of starting Claude Code. The command goes after `--`. Without `--`, a positional is read as a task or target; under `--no-task` it is dropped, and lmer warns that the container will open `bash` instead. Every command runs in a `bash -lc` login shell, by the same rule with or without `--no-task`/`--no-clone`: a single token is a command line (`--exec -- 'make test && echo OK'`), and several tokens are quoted one by one so their argument boundaries survive (`--exec -- python -c 'import sys'`). A single token is never quoted, so a program path containing spaces must be quoted inside it. The command's exit status becomes lmer's exit status. With no command at all it opens `bash`.
- `--no-clone` - Skip git clone, just run command (requires `--exec` and `--no-task`)
- `--no-task` - Run without selecting a task (exec mode only)
- `--workspace-volume <name>` - Use a Podman named volume for workspace persistence (currently not functional)
- `--workspace-bind <path>` - Bind mount a host path for workspace (currently not functional)
- `--user <user>` - Container user (e.g., `developer` or `0:0`)
- `--match-uid` - Run container as your host UID:GID (fixes SSH agent permissions)
- `--memory <size>` / `--cpus <cores>` - This launch's container memory cap and CPU quota, overriding every environment tier (`LMER_<TASK>__<REPO>__*`, then `LMER_<TASK>_*`, then `LMER_*`). Same grammars as those variables. Unlike them, an invalid value **aborts the run** instead of falling through to the next candidate: an explicit request is not something to silently substitute. Launch-side only — the platform's assistant launch passes them, and `POST /api/sessions` has no resource field (see **Scoped container resources**)
- `--root-userns` - Run as container root under the default rootless-podman map (env: `LMER_ROOT_USERNS`). Skips `--userns=keep-id` and therefore podman's whole-rootfs UID remap on a cold image — a sub-second start instead of minutes. **Requires rootless podman**, established by asking the engine (`podman info`), not by reading the local user id — a non-root client can be pointed at a **rootful** podman service via `CONTAINER_HOST`/`CONTAINER_CONNECTION`/ssh, where container root is host root. Refused against a rootful engine, and when `podman info` will not answer: an unestablished premise is not a satisfied one. The container is run with an explicit `--userns=host` (podman's name for the default rootless map), so an ambient `PODMAN_USERNS` or a `containers.conf` `userns` cannot quietly reinstate keep-id. On the host the process is still your uid with `no-new-privileges`; inside the container the agent is root and loses the non-root `developer` guardrail (it can write anywhere in the container rootfs). `IS_SANDBOX=1` is set for Claude Code so `--dangerously-skip-permissions` still works — only for this opt-in, never for an ad-hoc `--user 0:0`. Conflicts with `--user`/`--match-uid`
- `--branch <branch>` - Checkout a specific branch (applies to primary target only)
- `--ref <ref>` - Checkout a specific ref (tag or commit) (applies to primary target only)
- `--remote <name>` - Git remote name to use (required when local repo has multiple remotes)
- `--repo-url <url>` - Repository to clone, independent of the target; the target is then only `$LMER_TASK_TARGET` and the run slug (a label, an issue/MR URL or a thread permalink). See [Per-request targets with `--repo-url`](#per-request-targets-with---repo-url)
- `--mount-file HOST:CONTAINER[:MODE]` - Mount a single host file into the container at an explicit destination (repeatable). `HOST` supports `~`/`$VAR` expansion and must be an existing file; `CONTAINER` must be an absolute path; `MODE` is `ro` (default) or `rw`. Motivating case: `--mount-file ~/.kube/config:/home/developer/.kube/config` puts a kubeconfig where `kubectl` looks by default (no `KUBECONFIG` needed). Merges with `LMER_MOUNT_FILES` (env entries first, flags override on the same destination, last wins with a warning); any invalid entry aborts the run (fail-fast — see the env var entry for the rationale) (env: `LMER_MOUNT_FILES`)
- `--env-file <path>` - Load an additional `.env` file as the **highest-priority** `.env` source (above the working-directory `.env` and `~/.lmer/.env`, which still load; below variables already exported in the environment). Its variables are forwarded into the container like any other `.env`-sourced var. Useful when `lmer` is launched from a directory without the relevant `.env` — e.g. `lmer-slack-listener` spawns `lmer chat` from a scratch cwd and forwards its deployment `.env` this way (see `--lmer-env-file` / `LMER_SLACK_CHAT_ENV_FILE`). A path that does not exist is warned and skipped (non-fatal). Without isolation, a repo-routing key (`LMER_WORK_REPO`, `LMER_NAPKIN_REPO`, `LMER_TASKDEF_REPO`, `LMER_TASKDEF_REF`) or a token/credential key that came from another `.env` file produces a warning naming the key and source (never its value). Keys the platform daemon loaded from its own defaults are not warned about — a spawned assistant passes `--env-file` on purpose, and warning there would fire on every routine platform launch. The warning is a name-pattern heuristic, not proof of isolation: `lmer --show-env` is the reliable view of the effective set
- `--env-only` - Load only the explicit `--env-file` plus already-exported variables, skipping the working-directory `.env` and `~/.lmer/.env` on **both** the host and the container side. This is the isolation mode for running a second identity on a host whose `~/.lmer/.env` belongs to another one: a key absent from your `--env-file` no longer falls through from the state dir. Requires `--env-file`; the exported equivalent is `LMER_ENV_ISOLATED=1`, which also works without a file (exported variables only)
- `--verbose` - Enable verbose output (same as `LMER_VERBOSE=1`)
- `--debug` - Alias for `--verbose` (sets `LMER_VERBOSE=1`)
- `--manual-start` - Do not auto-inject `/start` into Claude on launch. By default the supervisor sends `/start` shortly after Claude is ready so the configured task begins immediately
- `--prompt <text>` - Follow-up prompt injected immediately after the auto-`/start`, so an automated run can hand Claude an extra instruction without manual typing (e.g. `lmer chat <issue-url> --prompt="research X online first"`). Claude queues input typed while it is still working on `/start`, so the prompt becomes the next conversation turn. Forwarded to the container as `LMER_START_PROMPT`. Ignored under `--manual-start` (nothing is auto-injected then)
- `--answer <text>` - Answer to the run's recorded open question. Forwarded to the container as `LMER_ANSWER` (this flag is the ONLY source — a host-exported or `.env` `LMER_ANSWER` is never forwarded); `work session-start` applies it before printing the resume brief (records a `question_answered` event, clears the question stop) so the fresh session resumes seeded with the question+answer pair. Ignored when the run isn't stopped on a recorded question. See `LMER_ANSWER` above and docs/RUN-STATE.md §2
- `--name <kebab>` - The run's name, a **label** forwarded to the container as `LMER_RUN_NAME` (this flag is the ONLY source — a host-exported or `.env` `LMER_RUN_NAME` is never forwarded) and recorded once by `work session-start` on the call that opens the record's session, under the `work name` rules: normalised to kebab-case. On schema 2 the launch name replaces a default or inherited label; only a legacy tree enforces per-project uniqueness, where a name another run holds is reported in the session's start output and the run stays unnamed (`work name <other>` renames it later). A name that lands is shown in that start output — the brief's `Run: <name> (slug: …)` header, or on schema 2 a `Run name: <name>` line under `This launch (lmer --name/--goal, already recorded):` — so the agent skips its naming step; nothing about a name can refuse a session. An empty value or a name with a newline is refused here (exit 2); with `--no-task` there is no run to record it in, so it is refused too; with `--exec` it is accepted and the host prints `ℹ️  --name/--goal are recorded by work session-start; this --exec command must run it for them to apply`. Every durability push prints a one-line reminder while the run is still unnamed. See `LMER_RUN_NAME` above and docs/RUN-STATE.md §4
- `--goal <text>` - The run's goal, forwarded to the container as `LMER_RUN_GOAL` (flag-only, as above) and recorded once by `work session-start` on the session-opening call; it replaces a goal inherited from a continuation source. The session's start output shows it as the current `Goal:`; a continuation's replaced goal appears only as `Predecessor goal (context only, replaced by the launch goal): …`. A multi-line goal is fine. An empty value is refused (exit 2), as is the flag with `--no-task`; with `--exec` the same note as `--name` applies. See `LMER_RUN_GOAL` above
- `--session <id>` - Session id of the run record this launch continues, forwarded to the container as `LMER_SESSION_ID` (this flag is the ONLY source — a host-exported or `.env` `LMER_SESSION_ID` is never forwarded, because every lmer container exports one and a child would inherit its parent's record). The id names **one launch inside the run's group** — a session directory's `<session-id>`, or its full `<session-id>--<name>`, as `work sessions` lists them — so the session writes in that record rather than minting a new one beside it; without it a relaunch of a run opens a fresh empty record and the launch you meant to continue is left as it was. A value that could not be a directory name (a path separator, `.`, `..`, empty, a glob character, or one padded with spaces) is refused here, before the container starts (exit 2), because nothing below refuses it: the container-side guards read an unusable id as *no* id at all, so the session would start, quietly file itself under a synthesized id or in the group's newest launch, and look completely normal until the launch you named turned out to be untouched. Whitespace is refused rather than trimmed — silently rewriting an id would send the launch to a directory you did not type. A legacy work repo has no session directories to name, so nothing there is addressed by the id — it is still this session's id in `owner` claims and events, exactly as an unnamed launch's would be. See `LMER_SESSION_ID` above and [Resuming a specific session by id](#resuming-a-specific-session-by-id)
- `--launch-uid <uid>` - The fresh execution uid this launch records under on a schema-2 work repo; a caller that mints one never reuses it. Platform use: the platform mints the uid and passes this flag so it can key the run `host/project/<uid>` from the start. Forwarded to the container as `LMER_LAUNCH_UID` (this flag is the ONLY source — a host-exported or `.env` `LMER_LAUNCH_UID` is never forwarded), where a uid that already names a record refuses the session start. Refused here (exit 2) unless it is 32 lowercase hex, and refused with `--session` (a schema-1 continuation already names the record it writes). See `LMER_LAUNCH_UID` above
- `--fastapi` - Expose a FastAPI endpoint inside the container that lets a controlling process drive Claude's stdin/stdout (`POST /input`, `GET /output`). The chosen port is published to `127.0.0.1` on the host. See [Supervisor and FastAPI Endpoint](#supervisor-and-fastapi-endpoint)
- `--fastapi-port-range LOW-HIGH` - Port range to pick a free FastAPI port from (default `8700-8799`). The host CLI picks one free port from this range before container start and publishes only that port
- `--fastapi-host <host>` - Inside-container bind host for the FastAPI endpoint (default `0.0.0.0` when `--fastapi` is set so the published port works)
- `--fastapi-token <token>` - Bearer token to require on FastAPI requests. If omitted a random token is generated and printed to stderr on startup
- `--no-thread-connectors` - Set the container's chat context for any Slack or matrix thread targets, but run no connector for them, claim no thread in the host registry and prepare no chat upload store — something else owns all three for this session. The platform daemon passes this for the sessions it spawns, because it runs those connectors itself (one process per session and thread) so a thread can be connected and disconnected while the session runs, issue #412. Nothing else should pass it: without a connector the thread neither hears the session nor reaches it
- `--ports <N>` - Allocate `N` free host ports and publish them into the container so a service Claude starts inside (e.g. a dev web server) is reachable from the host. The host CLI picks `N` currently-free ports from `--port-pool` before the container starts, publishes each on the host (loopback `127.0.0.1` by default, override with `--port-bind`) with the same port number inside and out, and exports the list to the container as `LMER_PORTS`. Startup aborts if `N` free ports can't be found. Also settable via `LMER_PORT_COUNT` (the flag wins). Bind services to `0.0.0.0` inside the container so the published mapping works. See [Port Passthrough](#port-passthrough)
- `--port-pool LOW-HIGH` - Inclusive port pool the `--ports` ports are picked from (default `8800-8899`, distinct from the FastAPI range so both features coexist). Also settable via `LMER_PORT_POOL` (the flag wins)
- `--port-bind <addr>` - Host bind address used when publishing the allocated `--ports` mappings (default `127.0.0.1`). Pass `0.0.0.0` to expose the ports on every host interface (so other machines on the LAN can reach a service Claude starts inside), or a specific IP to publish only on that interface. The address is also used to probe for free ports in the pool, so the picked ports are guaranteed bindable there. Also settable via `LMER_PORT_BIND` (the flag wins). The default is loopback for a reason — only widen it when you trust both the network and what the agent is running
- `--service <name>` - Compose service (or exact container name) to run `target-exec` commands in ([service mode](./SERVICE-MODE.md)). Requires `--checkout`. **Note:** since `--service-group` joined the parser, abbreviations of this flag (`--serv`, `--se`) are ambiguous and argparse refuses them; the full spelling is unchanged
- `--service-group <project>` - Compose **project** whose running services this session may target ([service groups](./SERVICE-MODE.md#service-groups-one-session-a-whole-stack)). Members are discovered from the `com.docker.compose.project` label, and the agent retargets `target-exec`/`target-logs` at any of them with the in-container `target-switch` — one session for a stack instead of one per container. Requires `--checkout`; combine with `--service <member>` to name the service the session starts on, otherwise it starts with nothing targeted
- `--checkout <path>` - Mount an existing local checkout as `/workspace` instead of cloning. Usable on its own; required by `--service` and `--service-group`
- `--allow-unlisted-push` - Allow a push-delivering task (one whose trusted `task.yaml` declares `push_delivery: true`, else `develop`, `followup`, `masterplan`, `modernize`, `release`) to start even when `LMER_PUSH_ALLOW_LIST` / trusted taskdef `push_allow` does not cover the target repository (sets `LMER_PUSH_ALLOW_WARNING` instead of failing at launch)
- `--effort <level>` - Reasoning effort for this launch: `low`, `medium`, `high`, `xhigh`, `max` or `auto` (case-insensitive). Sets `LMER_REASONING_EFFORT`, winning over an exported value and a preset's `env` (and a preset's `args`, as every command-line flag does); `--show-env` attributes it to `--effort flag`. An unknown level is refused (exit 2) rather than skipped. A blank value leaves the environment's answer in place. The platform passes it from the spawn body's `effort` field and the assistant's `effort` setting
- `--preset <name>` - Apply a named startup preset from `LMER_PRESETS_FILE` to this invocation. Also settable via `LMER_<TASK>_PRESET` (that taskdef only) or `LMER_PRESET` (any task); the flag wins over both. See [Startup presets](#startup-presets---preset--lmer_preset)
- `--list-presets` - List the presets available from `LMER_PRESETS_FILE` (name plus a summary of each preset's fields; env is shown as key names only) and exit
- `--agents <name,...>` - Comma-delimited preset names the session's agent may fan a task out to with the in-container `spawn-harness` tool. Also settable via `LMER_AGENTS` (the flag wins). Names are resolved against `LMER_PRESETS_FILE` **host-side** — a non-preset name whose model family implies a harness (e.g. `fable`) routes as a model-only agent; anything else unknown fails fast (exit 2) — and each preset contributes its `env` overlay plus `--harness`/`--prompt` folded from its `args` (harness into the overlay, prompt as the child's preamble), forwarded into the container as `LMER_SPAWN_AGENTS` + `LMER_SPAWN_AGENTS_CONFIG`; other launch-shaping preset config (`checkout`/`service`, remaining args) is ignored with a warning. Credential files of every implied child harness are mounted alongside the session harness's; a child harness with no host credential file warns at launch (#131). See [Fan-out agents in docs/PRESETS.md](./PRESETS.md#fan-out-agents---agents--lmer_agents)

**Note**: `--workspace-volume` and `--workspace-bind` options are currently not functional. The workspace uses the `/workspace` directory from the container image instead.

### Fan-out launch safety and timeout triage

Launch each `spawn-harness` invocation in its own Bash call. Never combine it
with a heredoc; if a combined call is unavoidable, append `</dev/null` to the
`spawn-harness` command. Current images detach the child's standard input, but
the explicit launch shape also protects sessions on older images and other
stdin-reading commands in the same call. Use the shell tool's managed
background facility instead of `nohup spawn-harness ... &`, so it tracks the
child through completion and captures its final output. See
[Fan-out agents](./PRESETS.md#fan-out-agents---agents--lmer_agents) for the
in-container workflow.

For Codex children, `Reading additional input from stdin...` appears on every
non-TTY run and is not the fault signal by itself. When a child times out,
inspect the beginning of `spawn-harness`'s stderr passthrough: if there is no
`OpenAI Codex v...` banner, the child stalled before startup. A failure footer
exists only with `--output` and retains the last 40 stderr lines, so it usually
does not contain the startup banner and cannot answer that question.

### Startup presets (`--preset` / `LMER_PRESET`)

Named startup presets — a local checkout to mount, a service container to target, extra environment variables, extra CLI flags — are defined once by the operator in the JSON file named by `LMER_PRESETS_FILE`; the same file serves Slack-selected and CLI-selected presets, and the format, validation rules, and trust model are documented in [docs/PRESETS.md](./PRESETS.md). A CLI invocation applies one by name:

```bash
# Flag form
lmer develop https://gitlab.example.com/group/project/-/issues/12 --preset my_service

# Env var form (the flag wins when both are given)
LMER_PRESET=my_service lmer develop https://gitlab.example.com/group/project/-/issues/12

# A project directory can pin a default preset via its .env
echo "LMER_PRESET=my_service" >> .env

# Per-taskdef form: applies to `lmer review …` only (issue #140)
LMER_REVIEW_PRESET=sol_review lmer review https://gitlab.example.com/group/project/-/merge_requests/7

# See what's available
lmer --list-presets
```

A preset can also be pinned **per taskdef** with `LMER_<TASK>_PRESET`, whose name derives from the taskdef id (uppercased, non-alphanumerics folded to `_`: `review` → `LMER_REVIEW_PRESET`, `code-review` → `LMER_CODE_REVIEW_PRESET`). Selection order is `--preset` > `LMER_<TASK>_PRESET` > `LMER_PRESET`, so a global default and per-task overrides can live side by side in `~/.lmer/.env`:

```bash
# ~/.lmer/.env
LMER_PRESET=default_config        # every task
LMER_REVIEW_PRESET=sol_review     # except review, which uses this
```

A `--no-task` invocation has no taskdef id, so only `--preset`/`LMER_PRESET` apply to it.

The preset supplies defaults: explicit exported variables override preset `env`, which overrides `.env`-file values, including defaults loaded by a platform daemon. Platform-owned invocation values stay protected. Explicit flags override preset `args` and environment (repeatable flags like `--mount-file` accumulate from both). The merged invocation is re-validated normally, and `--show-env` attributes applied variables to `preset (<name>)`. The full precedence contract, including platform launches and effort reporting, is documented in [docs/PRESETS.md](./PRESETS.md#environment-precedence).

Guard rails: an unknown name fails fast (exit 2) listing the available presets and naming what selected it (`--preset`, `LMER_<TASK>_PRESET`, or `LMER_PRESET`) — a taskdef-scoped var never silently falls back to `LMER_PRESET`; preset `args` must be known lmer flags — a bare positional, a literal `--`, or an unrecognized token fails fast (exit 2) rather than silently rebinding your command line; and a preset-supplied `--env-file` never loads (ignored with a warning — pass it on the command line instead). Details: [CLI-selected presets in docs/PRESETS.md](./PRESETS.md#cli-selected-presets).

### Supervisor and FastAPI Endpoint

Claude is launched through `lmer-supervisor`, a Python process that sits between your terminal and the Claude CLI. It allocates a PTY and forwards keystrokes/output transparently. The supervisor can also expose a FastAPI control plane.

**Auto `/start`** — by default `/start` is typed into Claude after a short delay so an lmer task begins without manual intervention. Because the trailing Enter is occasionally swallowed during Claude's startup re-render (leaving `/start` typed but unsubmitted), the supervisor (1) pre-clears cooked-mode PTY flags before fork so the CR isn't translated to LF, (2) defers injection until Claude has actually rendered the input prompt glyph (`❯`) so any startup modal/dialog has had a chance to clear, and (3) follows the initial `/start\r` with a few bare carriage-return nudges to re-trigger submission; each nudge is a no-op once `/start` has gone through. Tune the gap between nudges with `--auto-start-nudge-delay` (or `LMER_AUTO_START_NUDGE_DELAY`) and the maximum prompt-ready wait with `--auto-start-ready-timeout` (or `LMER_AUTO_START_READY_TIMEOUT`). Disable auto-start entirely with `--manual-start` (or `LMER_MANUAL_START=1`) when you want to drive Claude yourself.

**Follow-up prompt** — pass `--prompt "<text>"` (or set `LMER_START_PROMPT`) to have the supervisor type and submit an extra instruction shortly after the `/start` injection. Claude queues input typed while it is still working on `/start`, so the prompt lands as the next conversation turn — handy for automating `lmer chat <issue-url> --prompt="research X online first"`. The supervisor waits `LMER_START_PROMPT_DELAY` seconds (default `2.0`, also `--start-prompt-delay`) before typing the prompt so `/start` has registered as a slash command first; on a slow system too short a gap makes the prompt land on the same input line as `/start`. Raise it if you still see `/start <prompt>` collapsed onto one line. It is part of the auto-start flow, so it is ignored under `--manual-start` (where nothing is auto-injected).

**FastAPI endpoint** — pass `--fastapi` (implied by a Slack or matrix thread target) to expose the control plane (bearer-token protected). Besides the two routes below it serves the session **bus** — `POST /messages`, `GET /messages`, `POST /messages/ack`, `GET /messages/questions` — documented in [COMMS.md](./COMMS.md), and `POST /send-now` with `/healthz`'s `queued`, which deliver a message queued in a busy harness at once ([SEND-NOW.md](./SEND-NOW.md); `lmer-ctl send --now` and `lmer-ctl send-now`):

- `POST /input` — body `{"data": "...", "append_newline": true, "sanitize": true, "preserve_slash_commands": true}` writes to the active harness's stdin. Since the unified channel the *submitted* form of this route is deprecated on the daemon's side (it becomes a bus record; see [COMMS.md](./COMMS.md) §8) and only the keystroke form stays; the supervisor's own route keeps both. `sanitize` is optional (absent means false) and says that the text is prose intended to steer the session, whether it came from the web chat composer or `lmer-ctl send`. When it is set **and** the payload's first character is one of the harness's **first-column escapes**, the supervisor prepends `". "`, so the TUI reads words rather than a command (issues #254, #272, #321). `lmer-ctl send` also sets optional `preserve_slash_commands`: orchestration slash commands are deliberate, so only that caller leaves a leading `/` live while retaining the other guards. The web composer omits it and keeps the full prose guard.

  The escapes are per-harness data (`HARNESS_FIRST_COLUMN_ESCAPES` in `lmer_cli.supervisor`): Claude guards `!` (bash), `#` (memory), and `/` (slash commands), while Codex guards only `!` (local shell). Codex `/` and `@` syntax is not defused. The separate harness-command translation still expands a submitted Codex `/followup` into the plain-text instruction that invokes the follow-up hook; sanitisation leaves the slash untouched before that translation. Pi's known `/` escape is recorded but not transformed because an inert visible prefix has not been established for that composer. User-defined harnesses and unflagged calls remain byte-for-byte passthrough.

  The test is on the payload exactly as sent, with no stripping, so `" !206"` is not touched. A dot rather than a space is deliberate: whitespace trimming could expose the escape again, while `.` survives. The remaining assumption is that `.` is not itself a first-column escape. These sets are the project's recorded observations, not harness interfaces; the import-time check proves only that no recorded set contains the prefix character. A missing escape preserves the old command-execution risk, a spurious entry costs a visible `. `, and a harness update that starts treating `.` as an escape cannot be detected here. The prefix remains visible in the transcript.

  The delivery receipt (`payload_sha256`, `payload_length`) describes the **pre-transform** bytes, so `bytes_written` includes the two-byte prefix and any protocol/submit bytes. Text and Enter are separate writes: a CR in the same write can be read as pasted content instead of submission. The supervisor waits, within a bound plus `LMER_SUBMIT_ENTER_DELAY`, for `TIOCINQ` evidence that the child read the text before sending Enter. A payload ending in `\r` already carries its Enter; trailing `\n` stays literal. Set `append_newline: false` to type without submitting.

  The parenthetical above about rendered prompt directories now applies only to
  pi. Codex still treats `/` as command syntax, but current releases no longer
  discover lmer's former custom-prompt files.

  The Enter itself is sent **once**, with no follow-up bare-CR "nudges": a bare CR is a no-op only against an empty input box with no dialog on screen, and this endpoint is called mid-session, when a tool-permission prompt is exactly what may be up — a second CR would take that prompt's default.

  Codex and Pi wrap the text write in the terminal's bracketed-paste start/end
  sequences before that single Enter, including an unsanitized Codex payload
  beginning with `!`; the shell escape executes from a paste, so removing the
  paste boundary would only regress long-payload delivery. Claude does the same for prose, including
  sanitized chat, but leaves a column-one `!`, `#` or `/` payload as keystrokes:
  Claude enables mode 2004 yet a pasted slash command was measured opening its
  autocomplete without executing (#210). Their installed TUIs were probed to
  enable the protocol, so the
  paste end is an explicit parser boundary instead of a timing prediction. A
  payload that already contains the paste-end control sequence is left
  unframed, preventing the remainder from escaping the bracket and being read as
  keystrokes. Protocol bytes count in `bytes_written` but not in
  `payload_length` or `payload_sha256`; user-defined harnesses retain
  text-then-Enter with no framing unless future support is established. The
  regression fixture verifies one 6.6 KB fenced message end to end; behavior
  above the 8,000-character control-plane limit is not claimed. On a
  submitted Codex message whose entire command token is
  `/followup`, the text becomes a plain instruction to run
  `/Agents/global/hooks/followup.sh`; arguments and line endings are preserved,
  non-matching prose and raw `append_newline: false` keystrokes are untouched,
  and receipts continue to cover the caller's original bytes.

  Since the supervisor writes to the PTY and cannot see whether the TUI registered the CR as a submit, the reply reports what it can and no more:

  ```json
  {"bytes_written": 9, "submit_confirmed": false,
   "note": "Enter was sent after the text. …submit it from the session's terminal view.",
   "submit_text": "read"}
  ```

  `submit_text` reports the half of the delivery that *is* observable — whether the harness was seen taking the text — with three values rather than a flag, because "not observed" is neither a clean delivery nor a warning: `read` (seen taken, so the Enter behind it cannot have been absorbed into the same read), `unread` (seen queued and still queued when the wait ran out — the reading that explains a message left in the input box), and `unknown` (nothing observed: no terminal to probe, or the harness took the bytes before the first probe could see them — the ordinary answer on a responsive session, not a failure report).

  All three fields appear only when `append_newline` is true — a keystroke presses no Enter, so it has no submit to be unsure about — and `POST /api/sessions/{id}/input` forwards them unchanged, omitting `submit_text` entirely for a session whose image predates it rather than inventing a value. A client that needs certainty should watch `/output` or the session's terminal view. (The auto-`/start` path above keeps its nudges: it fires once at startup behind an observed prompt-ready marker, before any permission prompt can exist.)

  **What a payload actually does at the far end**, established against a real Claude Code 2.1.220 TUI on a PTY (issue 194) rather than reasoned about, because two plausible-sounding theories about it were both wrong:

  - **A multi-line payload arrives whole and submits once.** `"line one\nline two\r"` is recorded by the harness as a single turn, embedded newline intact — the LF is inserted as a literal newline in the input box and the trailing CR submits the lot. It does **not** submit at the first newline, and it does not sit unsent. So there is no need to split a message, and splitting one would make two turns out of it.
  - **A dialog on screen swallows the whole message, not just the Enter.** With a modal up (a permission prompt, the trust dialog, a picker) the typed text is discarded *and* the CR answers the dialog with its default. Nothing about that is visible in the reply: the write succeeded, so `bytes_written` is the full payload and the session heard nothing.
  - **A payload written while the TUI is mid-redraw is discarded** the same way, which is what the auto-`/start` path's readiness marker and settle delay exist to avoid.
  - The prompt glyph is **not** evidence that no dialog is up: `❯` is also the selection cursor in Claude's own menus. That is why this endpoint reports the uncertainty instead of trying to detect the screen state.

  A client that shows a human what it sent must therefore not turn a 200 into "delivered and read". The control UI's chat holds the sent message as pending until the session's own transcript has it; past a short grace window it renders the message like any other the operator sent, assuming delivery rather than warning about it (issue #254 — message loss is exceedingly rare, and the warning fired on every ordinary mid-turn send). The rare genuinely-lost message remains visible in the terminal view, where both cases above can be told apart.
- `GET /output?cursor=N&timeout=S` — returns buffered output past `cursor` with optional long-poll timeout
- `GET /healthz` — liveness probe (also requires the bearer token)

The host CLI picks one free port from the configured range before the container starts and publishes only that single port to `127.0.0.1` on your host. The picked port is passed into the container via `LMER_FASTAPI_PORT` so the supervisor binds to it inside; this lets multiple `lmer ... --fastapi` sessions coexist on the same host with default flags. Both `LMER_FASTAPI_PORT` and the bearer token (`LMER_FASTAPI_TOKEN`) are exported in the in-container environment so processes spawned by Claude can discover them; the chosen port and a hint about the token are also printed to stderr on startup.

#### Talking to a running session — the `lmer-pipe` CLI

The supervisor ships with a thin client called `lmer-pipe` that wraps the FastAPI endpoint so you don't have to assemble curl + jq pipelines. Every subcommand reads `LMER_FASTAPI_PORT` and `LMER_FASTAPI_TOKEN` from the environment by default, so once you've exported them you get one-liners:

| Need to                                | Command                       |
|----------------------------------------|-------------------------------|
| Type something at Claude's prompt      | `lmer-pipe send "/followup"`  |
| See everything Claude has produced     | `lmer-pipe read`              |
| Stream output live (`tail -f` style)   | `lmer-pipe follow`            |
| Stream only new output, skip backlog   | `lmer-pipe follow --from-end` |
| Check the endpoint is alive            | `lmer-pipe health`            |

Connection settings can also be passed as flags (`--port`, `--token`, `--host`, `--url`) and `--json` is available on every command if you'd rather pipe to `jq`.

#### Foreground example

```bash
lmer chat https://github.com/owner/repo --fastapi --manual-start
# Stderr will show the published port and a hint about the token.

# In another terminal:
export LMER_FASTAPI_PORT=8742
export LMER_FASTAPI_TOKEN=<token from stderr>

lmer-pipe send "/start"
lmer-pipe read
```

#### Running lmer in the background and checking in on it

The FastAPI endpoint is the natural way to drive a long-running lmer session you don't want to babysit at a TTY. Pin the port and token up front so the helpers can find the endpoint without scraping logs, launch detached, then use `lmer-pipe` to drive it.

**Step 1 — pin a port and token, launch detached:**

```bash
export LMER_FASTAPI_PORT=8780
export LMER_FASTAPI_TOKEN="$(openssl rand -hex 24)"

mkdir -p ~/lmer-runs/issue-31
nohup lmer chat https://gitlab.example.com/group/project/-/issues/31 \
    --fastapi \
    --fastapi-port-range "${LMER_FASTAPI_PORT}-${LMER_FASTAPI_PORT}" \
    --fastapi-token "${LMER_FASTAPI_TOKEN}" \
    > ~/lmer-runs/issue-31/stdout.log \
    2> ~/lmer-runs/issue-31/stderr.log < /dev/null &
disown
echo "PID=$! PORT=${LMER_FASTAPI_PORT}"
```

By default `/start` is auto-injected, so once the container is up Claude starts working on the issue immediately. Add `--manual-start` if you'd rather kick things off yourself with `lmer-pipe send /start`.

**Step 2 — wait until the endpoint is up:**

```bash
until lmer-pipe health >/dev/null 2>&1; do sleep 1; done
echo "lmer is up"
```

**Step 3 — see what Claude has done so far:**

```bash
lmer-pipe read
```

**Step 4 — follow output live:**

```bash
lmer-pipe follow            # full backlog then live tail
lmer-pipe follow --from-end # only new output
```

`follow` long-polls for up to 15 s per request, so it won't busy-spin while Claude is thinking. Hit Ctrl-C to stop. If the follower falls so far behind that older bytes get evicted (the buffer holds the most recent 1 MiB), a warning is printed to stderr.

**Step 5 — type something at Claude:**

```bash
lmer-pipe send "/followup"
lmer-pipe send "yes please continue"
lmer-pipe send "/start" --no-newline   # raw, no trailing newline
```

Anything you'd type at Claude's prompt — slash commands, free-form text — works the same way.

**Step 6 — stop the session:**

Ask Claude to exit the way you would interactively:

```bash
lmer-pipe send "/exit"
```

Or, as a hard fallback, stop the container directly:

```bash
podman ps --filter ancestor=lmer --format '{{.ID}} {{.Names}}'
podman stop <container-id>
```

#### Driving lmer from inside the container

When something running *inside* the container (Claude itself, a hook, a script Claude spawned) wants to interact with its own session, the supervisor has already exported `LMER_FASTAPI_PORT` and `LMER_FASTAPI_TOKEN` into the in-container environment. The same `lmer-pipe` commands work with no extra setup.

#### Raw HTTP (alternative to `lmer-pipe`)

If you'd rather avoid `lmer-pipe` and call the endpoint directly:

```bash
curl -sS -H "Authorization: Bearer $LMER_FASTAPI_TOKEN" \
     -H 'Content-Type: application/json' \
     -d '{"data": "/start", "append_newline": true}' \
     "http://127.0.0.1:$LMER_FASTAPI_PORT/input"

curl -sS -H "Authorization: Bearer $LMER_FASTAPI_TOKEN" \
     "http://127.0.0.1:$LMER_FASTAPI_PORT/output?cursor=0&timeout=5"
```

#### Tips

- **Multiple parallel sessions.** The host CLI publishes only the single port it picked, so leaving `--fastapi-port-range` at the default and running several `lmer ... --fastapi` invocations in parallel works out of the box — each picks a distinct free port from `8700-8799`. Set `LMER_FASTAPI_PORT` differently in each shell when using `lmer-pipe` against multiple sessions.
- **Discovering the auto-picked port and token.** When you don't pin them, both are printed to stderr at startup (the host CLI logs the published port; the supervisor logs the same port plus a hint about the token). Inside the container, processes spawned by Claude can read them from `LMER_FASTAPI_PORT` and `LMER_FASTAPI_TOKEN`.
- **Auth is required on every request.** Including `/healthz`. Wrong tokens come back as `lmer-pipe: HTTP 401`.
- **The endpoint binds to `127.0.0.1` on the host.** Other machines on your network cannot reach it. If you need remote access, tunnel via SSH (`ssh -L 8780:127.0.0.1:8780 …`) rather than rebinding to `0.0.0.0`.
- **Restoring a follower.** Pass `--since N` to `lmer-pipe read`/`follow` to resume from a known cursor; anything older than `cursor - 1 MiB` will be reported as `dropped_bytes` in the response.

### Port Passthrough

When Claude runs a service inside the container that you want to test from your host browser — a dev web server, an API, a preview build — that service's port needs to be published out of the container. `--ports` automates this without making you hand-pick port numbers, which matters when several `lmer` sessions run at once.

```bash
# Allocate 2 free ports and publish them to the host (loopback only).
lmer chat <repo> --ports 2

# Pick from a custom pool instead of the default 8800-8899.
lmer chat <repo> --ports 3 --port-pool 9000-9099

# Publish the allocated ports on every host interface, not just loopback —
# so other machines on the LAN can reach a service Claude runs inside.
lmer chat <repo> --ports 2 --port-bind 0.0.0.0

# Same thing via environment variables (the CLI flags take precedence).
LMER_PORT_COUNT=2 LMER_PORT_POOL=9000-9099 LMER_PORT_BIND=0.0.0.0 lmer chat <repo>
```

How it works:

- The host CLI picks `--ports` (or `LMER_PORT_COUNT`) currently-free ports from the pool (`--port-pool` / `LMER_PORT_POOL`, default `8800-8899`) **before** the container starts, and publishes each with `-p <bind>:PORT:PORT` — the same port number inside and out. The bind address comes from `--port-bind` / `LMER_PORT_BIND` (default `127.0.0.1`).
- The chosen ports are exported into the container as `LMER_PORTS`, a comma-separated list (e.g. `LMER_PORTS=8842,8857`). Claude (or anything it spawns) reads that variable to learn which ports it may use.
- Because allocation happens on the host before start, running multiple `lmer ... --ports N` sessions in parallel works out of the box — each picks a disjoint set of free ports from the pool. The free-port probe runs on the configured bind address so the picked ports are guaranteed bindable there.
- By default the ports publish to `127.0.0.1` only, so a service is reachable from your local machine but not network-exposed. Pass `--port-bind 0.0.0.0` (or a specific interface IP) to expose them more widely — only do this when you trust the network and what the agent is running. Services Claude starts must bind to `0.0.0.0` inside the container (not `127.0.0.1`) for the published mapping to reach them, regardless of `--port-bind`.
- If the pool doesn't have enough free ports to satisfy the request, startup aborts with a clear error rather than starting with fewer ports than asked for.

The default pool (`8800-8899`) is deliberately distinct from the FastAPI range (`8700-8799`), so `--ports` and `--fastapi` can be combined in one session without colliding.

### Validating a plexus (`lmer-schema validate`)

[SCHEMA.md](./SCHEMA.md) is the normative layout of a work repo migrated to the lmer schema (a *plexus*, marked by a `_lmer.yaml` manifest at its root). `lmer-schema validate` is that document's executable form: it reads a tree, reports everything that does not conform, and never writes, moves, or repairs anything.

```bash
# The spelling that always works, from a checkout.
PYTHONPATH=src python -m lmer_schema.cli validate /work

# The same command via the console entry, once the package is installed.
lmer-schema validate /work
```

For the operator's view — what each path is for, and a step-by-step migration plan with the findings to expect at each step — see [SCHEMA-GUIDE.md](./SCHEMA-GUIDE.md).

`lmer-schema = lmer_schema.cli:main` is a declared console script, but a console script only reaches `PATH` after the package is (re)installed — so `python -m lmer_schema.cli` is the spelling used throughout this section.

`PATH` is the plexus **root** itself: the directory holding `_lmer.yaml` in schema form. Nothing climbs to a parent. A tree with no manifest is not an error — it is **legacy form**, recognised and read in place, and checked at the lenient tier described below.

#### Exit codes

| exit code | meaning |
|---|---|
| `0` | Conformant: no ERROR findings. Warnings and informational findings are allowed and **never block**. |
| `1` | Not conformant: one or more ERROR findings. |
| `2` | Unusable input: there is no tree to judge. `PATH` is not a directory, or a `_lmer.yaml` is present but cannot be parsed — a broken manifest never silently demotes a tree to legacy form. |

A **usage error is exit `2` as well**: an unknown flag, a missing command, a non-integer `--stale-after`, `--list-checks` given alongside a command. It is the same statement as unusable input — what the command was given cannot be validated. The message goes to **stderr, and nothing at all is written to stdout**, so a consumer piping stdout into a JSON parser sees either one valid document or nothing.

These are the validator's own codes, deliberately not the `0`/`2`/`64` codes of the `sources` CLI (see [`bin/doctor`](#bindoctor)).

#### Flags

| flag | effect |
|---|---|
| `--json` | Emit one JSON document on stdout instead of text. Accepted before or after the command (`--json validate PATH` and `validate PATH --json` are the same invocation). |
| `--plexus-repo-url URL` | The remote this plexus repo itself was cloned from, for the manifest's same-host `sources:` guard. See below. |
| `--stale-after DAYS` | How long an `in-progress` session may go untouched before `record.session-stale` reports it, in days (default `14`). Informational only — it can never change the exit code. |
| `--list-checks` | Print the registered check codes with their severities and tiers, then exit `0`. Takes no command. |
| `-h`, `--help` | Usage, on stdout, exit `0`. |

#### Text output: an ordered fix-list

The text output is not a log and not a summary. It is a numbered list, most severe first, each entry naming the severity, the stable machine code and the repo-relative path, then the message and any detail — work down it and the blocking findings are done first. One verdict line closes it.

```
$ python -m lmer_schema.cli validate .
lmer-schema validate: . — schema form

fix list — 1 finding(s), most severe first:
  1. ERROR  index.dangling-link  lmer/_specs/2026-08-25-develop-issue-353-20260824-165230-2-31245--spec.md
     index symlink target does not exist
     detail: target: ../_runs/develop-issue-353/20260824-165230-2-31245/spec.md

not conformant: 1 error(s), 0 warning(s), 0 informational. Fix the errors above, in order.
```

In a **legacy** tree the verdict says out loud what the exit code cannot: the list is a migration aid, not a gate.

```
$ python -m lmer_schema.cli validate .
lmer-schema validate: . — legacy form

fix list — 2 finding(s), most severe first:
  1. INFO   manifest.absent  .
     no _lmer.yaml: this is a legacy tree, recognised and read in place; the validator's findings are the list to fix before adopting the schema
  2. INFO   tree.legacy-project-home  example.com/group/lmer
     legacy `{host}/{project}` project home `example.com/group/lmer`, read in place; it becomes a short-name project by gaining a registry entry (Appendix A).

conformant: 0 error(s), 0 warning(s), 2 informational — a legacy tree, checked at the lenient tier: the list above is a migration aid, not a gate.
```

#### How the strictness tiers become findings

SCHEMA.md's [Inventory](./SCHEMA.md#inventory) assigns every schema path a strictness tier, and the validator implements those rows. Each registered check code carries the tier of the surface it checks, which is what `--list-checks` prints in its third column:

| tier | what the validator reports |
|---|---|
| `machine` | Machine-owned surfaces — `_*` directories, state files, indexes, the manifest. A shape violation is an ERROR; an unknown file inside is a WARN. Most codes live here. |
| `free-form` | Napkin bodies, knowledge pages, info prose, plan bodies: content is never read. The directory *name* is still schema-owned, so a code here could only ever be about the name of a thing — no code is registered against this tier today. |
| `opaque` | A foreign writer's tree (`_agents/mirrors/`, an orchestration bundle): checked no further than its existence. |
| `legacy` | A pre-schema name — `runs/`, `specs/`, `agent-files/`, a `{host}/{project}` project home. Recognised, read in place, reported INFO, never required to move. |
| `not-schema` | The documented holding form of [host buckets](./SCHEMA.md#host-buckets): INFO, and never affecting conformance. The one exception is `tree.bucket-collision`, an ERROR — a registered remote whose `{host}/{project}/` path is still a real directory is a split tree, and work would land in two places. |

**The legacy tier is a downgrade table, not a second set of checks.** In a tree with no manifest, integrity findings that are ERROR in schema form are softened, while shape findings are not: a corrupt `state.yaml` is broken in any form. `--list-checks` marks every tier-sensitive code with the severity it carries in a legacy tree — today `index.dangling-link`, `index.entry-without-file` and `agents.memory-entry-without-file` drop ERROR to WARN, `agents.memory-scope-mismatch` drops WARN to INFO, and `manifest.sources-legacy-file` drops WARN to INFO. The same downgrades apply to the *contents* of a host bucket inside a schema-form tree, because a bucket is a repo the plexus has not adopted yet.

**The generated README index blocks** have two codes of their own. `index.readme-missing` (INFO) names a project that holds run records while its `README.md` carries no generated index block yet — the project's next durability push, or `lmer-schema index --write`, creates it. `index.readme-stale` (WARN) names a block that no longer matches a fresh render of the records (or, at the plexus root, of `_lmer.yaml`), markers that are malformed, or hand text holding a line git would read as a conflict marker (seven `=`, `<`, `>` or `|` at column 0), which the generator refuses to stage — so that block will never refresh until the line is indented or lengthened. The validator re-renders the block with the kernel that writes it and compares the text exactly: no git, no clock. It therefore renders what is on disk, and a checkout holding unpushed records may warn where a clean clone is silent; validate a clean clone when the verdict matters. A block whose format token is newer than this runtime's is left alone. [Rendering the index blocks](#rendering-the-index-blocks-lmer-schema-index) below previews and applies the fix.

Unusable input suppresses everything below it rather than reporting a short, misleadingly clean tree: the run adds one `runner.checks-skipped` INFO naming what did not run.

#### `--json`: the document the machine reads

`--json` prints exactly one JSON document on stdout and nothing else. Its keys are a consumed contract:

```json
{
  "schema": 1,
  "tool": "lmer-schema",
  "form": "schema",
  "exit_code": 1,
  "unusable": null,
  "counts": { "error": 1, "warn": 0, "info": 0 },
  "findings": [
    {
      "code": "index.dangling-link",
      "severity": "ERROR",
      "path": "lmer/_specs/2026-08-25-develop-issue-353-20260824-165230-2-31245--spec.md",
      "message": "index symlink target does not exist",
      "detail": "target: ../_runs/develop-issue-353/20260824-165230-2-31245/spec.md"
    }
  ]
}
```

- **`schema`** — version of *this document*, not the plexus's `schema:`. Bumped when the shape changes in a way a reader must notice.
- **`tool`** — always `"lmer-schema"`, so a document found on its own says what wrote it.
- **`form`** — `"schema"` or `"legacy"`: the two answers of form detection, and therefore which severity table the findings were resolved against.
- **`exit_code`** — the same integer the process exits with, so a stored document carries its own verdict.
- **`unusable`** — `null`, or the reason the input could not be judged. When it is non-null, `exit_code` is `2`.
- **`counts`** — `{"error": N, "warn": N, "info": N}` over the findings below.
- **`findings`** — the fix-list in report order, most severe first. Every entry has exactly five keys:
  - **`code`** — the stable `<namespace>.<name>` machine code (`manifest.*`, `registry.*`, `tree.*`, `agents.*`, `record.*`, `index.*`, `runner.*`). Renaming one is a breaking change of this output.
  - **`severity`** — `"ERROR"`, `"WARN"` or `"INFO"`.
  - **`path`** — repo-relative POSIX, `"."` for the plexus root. Never absolute.
  - **`message`** — the one-line human text.
  - **`detail`** — supporting text (a symlink target, an offending value), or `null`.

The envelope deliberately does **not** carry the path that was validated. Every finding path is repo-relative and this document gets copied around, so one absolute path in it would leak the machine layout of whoever ran the validator. The text output does print the target, because that output goes to the terminal of the person who typed the command.

#### `--list-checks`: the check inventory

`--list-checks` prints one row per registered code, in code order, and exits `0`:

```
<code>  <SEVERITY>  <tier>  [flags] <summary>
```

The severity is the second field so the table stays greppable and `awk`-able. Two flags can appear before the summary:

- **`[legacy <SEVERITY>]`** — the code is tier-sensitive: this is the severity it carries in a legacy tree.
- **`[unreachable at schema 1]`** — the code is registered but cannot fire at this lmer's schema support.

```
index.dangling-link           ERROR  machine  [legacy WARN] a `_specs/`/`_plans/` index symlink or a `<session-dir>/<artifact>.md` bundle link whose target does not exist
manifest.schema-older         WARN   machine  [unreachable at schema 1] `schema:` is older than the newest this lmer knows; a newer schema is available
tree.host-bucket              INFO   not-schema  a host bucket: an unnamed repo's work, awaiting adoption (D9)
```

Exactly one code carries the unreachable flag today, and it is worth knowing why rather than looking for the warning it advertises. `manifest.schema-older` needs a *supported* schema older than the newest this lmer knows; at schema 1 the supported set is `(1,)`, so an older `schema:` integer is unsupported input — exit `2`, like a newer one — and never that WARN. The flag is computed from the schema constants rather than hard-coded per release, so it disappears by itself the day schema 2 ships. The full reason is the `unreachable` value in the JSON inventory.

`--list-checks --json` prints `{schema, tool, checks}`, where each check is `{code, severity, legacy, tier, summary, unreachable}` — `legacy` is the tier-sensitive severity (equal to `severity` when the code is not tier-sensitive) and `unreachable` is `null` or the reason.

`--list-checks` takes no command: `lmer-schema validate PATH --list-checks` is a usage error (exit `2`).

#### `--plexus-repo-url` and the same-host `sources:` guard

The manifest's `sources:` entries are declared remotes the container clones with the work-repo credential, so `manifest.sources-cross-host` refuses a `sources.<name>.repo` sitting on a different host than the plexus repo itself (the same rule as [Same-host trust](#same-host-trust-rule)). Nothing inside the tree says what the plexus repo's own remote is. `--plexus-repo-url URL` is how you tell it, and **without it that one comparison is simply skipped** — every other check runs unchanged.

There is exactly one case where the environment answers instead. When `PATH` resolves to `$LMER_WORK_REPO_PATH`, the tree being validated *is* this session's work repo, so `$LMER_WORK_REPO` (then the older `$LMER_REPO_URL`) really is its remote, and it is used as the default. The two paths are compared **resolved**, so a symlinked, relative or trailing-slash spelling of one directory still matches; an unset, empty or non-matching `LMER_WORK_REPO_PATH` is never an error, it just leaves the guard disarmed.

For **any other** `PATH` the flag is the whole answer, and the guard stays disarmed without it. A conformance verdict must never depend on an ambient variable: a work-repo URL that merely happens to be exported is no evidence about the tree named on the command line, and judging the same bytes two ways depending on who ran the command would be a false positive and a false negative in one — in ERROR findings that land in the stored JSON document.

#### Rendering the index blocks (`lmer-schema index`)

Every durability push of a session renders the generated index block of its project's `README.md` — one row per committed run record under `_runs/`, newest first, between `<!-- lmer:index:start -->` and `<!-- lmer:index:end -->` — and stages it with the record ([SCHEMA-V2.md](./SCHEMA-V2.md), Project index). `lmer-schema index` is the backfill and the preview of the same thing, for every project README at once and for the root `README.md`, whose block (the project list, rendered from `_lmer.yaml` plus a fixed legend) nothing else writes.

```bash
# Preview: one action per file, exit 1 while anything would change.
PYTHONPATH=src python -m lmer_schema.cli index /work
PYTHONPATH=src python -m lmer_schema.cli index /work --diff

# Apply, under the checkout's mutation lock. Nothing is committed.
PYTHONPATH=src python -m lmer_schema.cli index /work --write

# Publish. `work commit` carries the project READMEs; no push ever stages the
# root README.md, so commit that file explicitly through the normal gated commit.
work commit
```

`PATH` is the plexus root. Every registered project directory gets a README — one with `_No run records yet._` when it holds none — and text outside the markers is never touched: a README without a block gets the block appended after one blank line (the hand text's trailing newlines are normalised that once); a README with a block has the marked span replaced and nothing else.

The output is one line per file, the root first and then the projects in the shared walk's order (registered projects, then host buckets):

| action | meaning |
|---|---|
| `create <path> (+N -0)` | no README there yet; one would be written with a heading and the block |
| `update <path> (+N -M)` | the block (or the appended block) differs from what is there; `N`/`M` are the lines added and removed |
| `unchanged <path> (+0 -0)` | the file already equals a fresh render |
| `refused <path> — <reason>` | the generator must not touch this file: `symlink`, `directory`, `malformed markers` (not exactly one start and one end marker, in order), `newer format` (the block's legend names a newer `lmer index format` than this runtime — upgrade lmer), `marker line in hand text` (seven `=`, `<`, `>` or `|` at column 0 outside the markers, which the publication path's conflict-marker gate would refuse — indent or lengthen the line), `ignored` (the checkout's ignore rules would make `git add` refuse it), `missing directory`, or a project directory outside the write boundary: `project directory is a symlink` (or `lies below a symlink`), `project directory resolves outside the work repo`, `project directory lies inside a _runs/ record`, `project directory cannot be resolved` (the path could not be resolved at all) |

`--diff` prints a unified diff under every `create` and `update`. The run ends with one summary line: `Preview only. Re-run with --write to write N file(s).`, `Nothing to write; every index block is up to date.`, or — after `--write` — `Wrote N file(s); not committed — publish through the normal process (in a session: work commit)`. When the root `README.md` is among the files written, the tail is `not committed — commit the root README.md explicitly through the normal gated commit (work commit publishes project READMEs only)` instead. A refused file adds `N file(s) refused; fix the reason shown and run again.`

**The write boundary.** A project directory is written into only when it is the real directory its name says. The walk hands a registered short name over by name, and a symlink there passes a directory test, so an alias — `widgets -> ../elsewhere`, or a link into a run record — is `refused` before anything is read or written, in the preview as in `--write`: a write must never land outside the tree, and a record under `_runs/` is history that no index rewrites. The publication path holds a project directory to the same boundary and skips it with its usual one-line warning. Pointing `PATH` at a symlink to the plexus root is fine: the root is resolved first.

| exit code | meaning |
|---|---|
| `0` | nothing to change, or everything pending was written |
| `1` | a dry run with pending changes, or any `refused` file (in either mode) |
| `2` | unusable: `PATH` is not a directory, the manifest cannot be read, or the tree is legacy form — `Index refused: no _lmer.yaml — legacy trees are out of scope for the index; adopt the schema first` |

**On a git checkout** the command behaves exactly as the publication path will: a project's rows are the records whose `state.yaml` is tracked (an untracked sibling record — another session's unpushed work, a crashed container's leftover — is not listed, so no row can link to a directory origin will not have), and a README that `git check-ignore` reports is `refused ignored` rather than written to a path `git add` would reject. Off git, everything on disk is rendered. `--write` takes the checkout's cooperative mutation lock (`work_repo.transactions.work_mutation`), so it serialises with a session pushing in the same checkout, and it never commits. Inside a session `work commit` publishes the project READMEs it wrote (every push also sweeps a generated project README another run left dirty), but **never the root `README.md`**: the root stays off the push hot path by design, so no session's push stages it. Whenever the summary line names the root, commit `README.md` explicitly through the normal gated commit, as you would the manifest; otherwise it stays uncommitted and disappears with the container. Outside a session, commit the result as you would any edit. The in-container rebuild is `lmer-schema index . --write`, then `work commit` for the project READMEs, plus that explicit commit of the root when it was written; there is no `work` verb for it.

`--json` prints one document instead of the text: `{"schema": 1, "tool": "lmer-schema", "form": "schema", "write": <bool>, "files": [{"path", "action", "added", "removed"}, ...]}`, where a refused entry also carries `"reason"`. Paths are repo-relative; the document never carries the path that was indexed.

### Sessions and resume (`work sessions`)

**Schema 2:** each new execution gets an opaque UID and its own record.
`--source-session OLD` (or `--session OLD`) selects context for a fresh
execution; it never reuses OLD as the writer ID. Use only one source flag.
A source without a recorded sign-out requires an explicit decision, carried
as `--allow-unsigned-source OLD`, before continuation. Ambient host source and
acknowledgement values are not forwarded. The `session` metadata dictionary and
`session_start` event retain operator, hostname, start time, PID, harness,
model, effort, configuration and arbitrary extra fields. Secrets are scrubbed.
See [Schema 2](./SCHEMA-V2.md) for the current contract. The lineage/resume
behavior described below applies to schema 1 and legacy trees.

#### `work name` and `work seed`

- `work name <kebab-case>` — set the current record's name label. On schema 2
a name is a **label**: two records may share one, and a launch `--name`
replaces a default or inherited label. A record already frozen keeps its
directory: the verb prints `directory frozen at <old dir>; it will not be
renamed`. A legacy tree keeps per-project uniqueness.
- `work seed <taskdef> <target> [--goal …] [--name …]` — create a run record
for another slug without claiming it. On schema 2 it mints a fresh uid, writes
the record with `session.seeded_by`, and prints the uid and the launch line
`lmer <taskdef> [<target>] --source-session <uid>`; the record is a valid
continuation source needing no `--allow-unsigned-source`, and `work commit` /
`work session-end` publish it.

In a work repo migrated to the lmer schema the unit of record is the **session**: one launch writes one record, at `<project>/_runs/<slug>/<session-id>[--<name>]/`. Several launches against the same target share the `<slug>/` group — two people on one issue are two records — so "which run is this?" becomes "which *session* of this run?". `work sessions` answers it, and `--session <id>` is how a launch continues an existing record instead of opening a new one.

Both surfaces work in a legacy tree too. There one shared run dir per target holds every session's writes, so no session id describes it, and the rows say so rather than presenting a directory name as a launch. The file shapes are unchanged in either form — see [RUN-STATE.md](./RUN-STATE.md) for what is *in* a record, and [SCHEMA.md](./SCHEMA.md#sessions-and-runs) for where it lives.

#### `work sessions` — what is recorded, and what is live

`work sessions [--running] [--json] [--project NAME]` lists a project's run records, one row per launch, **grouped by slug and in start order within a slug** (the walk is group order; only the timestamp-first session ids inside one group make that start order, so `created` is not monotonic across the whole listing). Outside a container session (where `LMER_REPO_HOST`/`LMER_REPO_PROJECT` are unset), `--project NAME` targets any project in the work repository by short name or relative path, or running `work sessions` inside `<work-repo>/<project>/…` infers the project from CWD; when `/work` and `LMER_WORK_REPO_PATH` are absent, operator commands also discover `_lmer.yaml` by walking up from CWD (stopping at `.git`). It is **read-only and always exits `0`** without `--project` (exits `2` if `--project` cannot find the work repository or names an unknown project): no run context (a `chat` session with no repo target, or a work repo whose manifest cannot be read) is a normal state and is reported with the cause it actually has, never as a failure.

```
$ work sessions
Sessions: 3 (1 running, 1 orphaned)
  issue-353      20260825-120000-1-1  in-progress name=schema-docs phase=execute created=2026-08-25T12:00:00Z updated=2026-08-25T12:30:00Z ⚠️  orphaned (no live owner)
  issue-353      20260825-124000-2-7  in-progress name=schema-docs phase=execute created=2026-08-25T12:40:00Z updated=2026-08-25T12:50:00Z
  release-0-8-0  20260824-090000-3-2  complete    name=prep-080 phase=release created=2026-08-24T09:00:00Z updated=2026-08-24T18:40:00Z
```

The header counts the whole listing: `Sessions: <total> (<running> running, <orphaned> orphaned)`. Then, per row:

- **slug** — the run's slug, derived from the taskdef and target ([RUN-STATE.md §3](./RUN-STATE.md#3-slug-derivation)). Two rows sharing a slug are two launches against the same target. `?` when the record's state file could not be read.
- **session id** — the launch's `LMER_SESSION_ID`, which is also its directory name (a `--<name>` suffix added by the naming freeze is not part of the id: `<sid>` and `<sid>--<name>` are the same session). `-` in a legacy tree, where several sessions interleave in one run dir and none of them names it.
- **status** — the run status from `state.yaml` (`in-progress`, `complete`, …), or `?` when it could not be read.
- **`key=value` tails** — `name`, `phase`, `created`, `updated`, printed only when set, the way `work ledger` prints a row.
- **a trailing marker** — `⚠️  orphaned (no live owner)` for an `in-progress` record with no owner claim or a stale one, or `⚠️  state unreadable` for a record whose state file could not be parsed.

An empty listing prints `No sessions recorded`; with no run context, `No run context: <reason>`.

**`--running`** narrows the listing to records that are `in-progress` **and** not orphaned — something is live in them right now. An orphaned record is deliberately *not* running, and just as deliberately still listed without the flag: it is the resumable one, and hiding it is how a crashed session gets mistaken for a finished one. A record whose state cannot be read has no verdict at all, so it is never `--running` and always listed. The header is `Running sessions: <n>` rather than the full `Sessions: <total> (<running> running, <orphaned> orphaned)` count, since the other two numbers are what the flag filtered out. The empty case prints `No sessions running`.

Orphaned is a question about *this moment* — it reads the owner claim a session takes at start and clears at end. It is not the validator's `record.session-stale`, which asks on a much longer window whether a record has been abandoned altogether (see `--stale-after` above). Neither ever ends a run: an orphan is listable, resumable, and never auto-ended.

**On a schema-2 work repo** ([SCHEMA-V2.md](./SCHEMA-V2.md)) a record has no owner verdict — nothing there infers death from a claim or a timestamp — so instead of the orphaned marker each row ends with a **`state=<word>`** tail derived from the record itself and the listing's own clock, and the header counts those states (non-zero buckets only, in this order):

```
$ work sessions
Sessions: 3 (1 active, 1 ended not closed, 1 closed)
  chat  1a2b3c4d5e6f40718293a4b5c6d7e8f9  in-progress created=2026-10-02T00:53:12Z updated=2026-10-02T00:53:40Z state=ended, not closed
  chat  2b3c4d5e6f7a48192a3b4c5d6e7f8091  in-progress name=index-rollout phase=implement created=2026-10-02T00:54:03Z updated=2026-10-02T01:10:11Z state=active
  chat  3c4d5e6f7a8b4920ab3c4d5e6f708192  complete    name=docs-refresh phase=release created=2026-08-15T09:30:00Z updated=2026-09-09T05:40:00Z state=closed
```

- **`closed`** — `status` is `complete` or `archived`.
- **`waiting on question`** — `stop_reason` is `question`; a recorded question outranks a sign-out, the run is parked, not over.
- **`seeded`** — a `work seed` record nobody has run in yet (`session.seeded_by` set, no `session_start`); listed, never running.
- **`ended, not closed`** — in progress with a recorded final `session_end`.
- **`active`** — in progress, no sign-out recorded, `updated` within the last 14 days (the validator's `record.session-stale` window).
- **`stale`** — in progress, no sign-out recorded, quiet for longer than that. A reading of the record, not a verdict on the run: nothing here ever ends a run, and age or silence never means signed out.

The header buckets are spelled `seeded`, `ended not closed` and `waiting on question`. In a mixed schema-2 listing carrying older readable schema-1 records, those schema-1 rows also receive a `state` (in the `state=` tail and the `--json` entry) derived by the same rule from their own `status`, `stop_reason`, `updated` and sign-out — never from their schema-1 `orphaned` claim verdict — and count toward the header buckets so the header totals stay consistent. A schema-1-only listing is unchanged. `⚠️  state unreadable` marks only a record whose state file really could not be parsed; it never appears on a readable schema-2 row. **`--running`** keeps its meaning — in progress with something live in it — which on schema 2 is "no sign-out recorded", i.e. the `active` and `stale` rows; the header stays `Running sessions: <n>`.

**`--json`** emits `{"form": …, "count": N, "sessions": [...]}` on one line — `form` is `"schema"` or `"legacy"`, and with no run context the document carries `"detail"` with the reason and an empty list. Each session entry carries `id`, `dir_name`, `path` (absolute, in-container), `address` (`<slug>/<session-id>`, the run-area-relative name), `slug`, `name`, `status`, `stop_reason`, `phase`, `created`, `updated`, `owner` and `orphaned`; a schema-2 entry also carries `session` (the launch metadata block), `signed_out` and `state` — the same word the text row prints.

```
$ work sessions --json
{"form": "schema", "count": 3, "sessions": [{"id": "20260825-120000-1-1", "dir_name": "20260825-120000-1-1", "path": "/work/lmer/_runs/issue-353/20260825-120000-1-1", "slug": "issue-353", "name": "schema-docs", "status": "in-progress", "stop_reason": null, "phase": "execute", "created": "2026-08-25T12:00:00Z", "updated": "2026-08-25T12:30:00Z", "owner": null, "orphaned": true, "address": "issue-353/20260825-120000-1-1"}, …]}
```

A schema-2 entry, for comparison:

```
{"id": "2b3c4d5e6f7a48192a3b4c5d6e7f8091", "dir_name": "2b3c4d5e6f7a48192a3b4c5d6e7f8091", "path": "/work/example-project/_runs/chat/2b3c4d5e6f7a48192a3b4c5d6e7f8091", "slug": "chat", "name": "index-rollout", "status": "in-progress", "stop_reason": null, "phase": "implement", "created": "2026-10-02T00:54:03Z", "updated": "2026-10-02T01:10:11Z", "owner": {"session_id": "2b3c4d5e6f7a48192a3b4c5d6e7f8091", "claimed_at": "2026-10-02T00:54:03Z"}, "orphaned": null, "session": {…}, "signed_out": false, "state": "active", "address": "chat/2b3c4d5e6f7a48192a3b4c5d6e7f8091"}
```

A record JSON cannot represent — a hand-edited `state.yaml` whose unquoted timestamp YAML resolved to a native date, say — is listed with its address fields kept and everything read out of the state file nulled. It is never dropped, and the verb still exits `0`: an unreadable record disappearing from the listing is exactly the failure this listing exists to prevent.

#### Resuming a specific session by id

Two things can say which record a launch continues, and each covers a launcher the other cannot reach.

**`LMER_SESSION_ID` itself** is the container's own answer, and the one the platform uses. It is minted at container startup only when the host injected none, and `lmer --session <id>` injects it — which is what `POST /api/runs/resume` and `POST /api/runs/answer` do with the record they resolved and checked. Because everything in the container already reads that variable, nothing has to be threaded through the hooks: `hooks/start.py` runs `work session-start` with no `--session` at all, and the launch still lands in the named record.

**`work session-start --session <id>`** is the other, for a launcher that can call `work` but does not own the container's environment. It happens **exactly once per launch**: the named record is the one this session continues, and the call chains this harness's `LMER_SESSION_ID` into that record's `sessions:` lineage — so every *later* `work` invocation in the container, each a separate process knowing only its own session id, finds the same directory through the record itself. That is why there is no second environment variable to forward and keep in step with the directory. An id that names no session directory is refused (stderr, exit 2) rather than seeded as a new record; when the id is only a writer in another record's lineage, the refusal names that record's id to pass instead.

```bash
# Continue the record listed above rather than opening a new one.
work session-start --session 20260825-120000-1-1
```

`work resume --session <id>` briefs one record without joining it — the read-only half of the same addressing.

```bash
work resume --session 20260825-120000-1-1
```

What an id may name, and what happens when it does not:

- An id names **one launch inside this run's group** — the `<slug>/` the session derives — never a path and never a pattern. A value that could not be a directory name (`.`, `..`, an absolute path, a glob character) is refused by the run-state kernel with a message saying so; the read-only verbs report it and still exit `0`, and `session-start` is hook-facing and does the same. **Schema form only** — see the legacy note below.
- An id nothing occupies resolves to where that record *would* be written, which is what lets `session-start` seed it; `work resume` on it simply briefs a fresh run.
- `--session ""` is a request for a session that cannot exist, not a request for the launch's own record, and is refused as such (**schema form only**, as above).
- With no `--session`, routing is unchanged: this launch's own directory, then the record whose lineage already carries this harness id, then the launch's creation address. In a legacy tree there is one run dir per target and nothing is chained — **and `--session` is ignored there entirely**: a legacy tree has no session directories to name, so the flag is neither used nor validated, and neither of the refusals above fires. Passing it against a legacy work repo is a silent no-op, not an error.

One related case is automatic. When a stopped run is relaunched with a pushed answer (`lmer --answer "…"`), the relaunch is a new container, and left to itself it would mint a new session id and file the answer in a fresh empty record beside the one that asked — with the question still standing in the real record. The platform's answer route closes that directly: it injects the asking record's id as `LMER_SESSION_ID` (`lmer --session`), so the launch writes there from its first `work` call. For a launcher that carries only the answer, `work session-start` falls back to routing itself to the newest session of this run that is stopped on a question — the record the answer is actually about — and only when the relaunch has written no record of its own. Naming the session, by either route, is the direct one.

The condition the fallback yields on is that the launch **already has a record**, not that an id was injected, and the difference is worth stating because only one of them is guaranteed. The platform injects an id it resolved off disk, so its record always exists and the fallback always stands down: the two mechanisms cannot pick different records because only one of them ever answers. A hand-typed `lmer --session <id>` naming a record that does *not* exist yet, carried together with `--answer`, is the case where both are aimed — and there the fallback wins, the answer is applied where the question is (the useful outcome), and the id names an address the launch then does not use.

### Housekeeping (`work housekeep`)

`work housekeep [--apply] [--area napkin|plans|bundles|index|runs|buckets]
[--project NAME] [--archive-stale]` archives stale content and maintains the
indexes. It is a **dry run by default**; `--apply` performs the planned
changes and makes ONE commit (through the normal gated push, which also
refreshes each touched project's README). Areas run in execution order
`napkin`, `plans`, `bundles`, `index`, `runs`, `buckets`.

- **Areas and actions.** `napkin` decays untouched notes under `_napkin/`;
  `plans` retires done plan files past their TTL and re-points their
  `PLANS.md` line at the archive mirror; `bundles` flattens a legacy
  double-nested masterplan bundle in a stopped session; `index` tombstones a
  dangling `MEMORY.md`/`PLANS.md` entry in place (or re-points it at the
  `_archive/` mirror); `runs` archives stopped records; `buckets` lists host
  buckets awaiting adoption (INFO only).
- **Policy** comes from `_lmer.yaml housekeeping:`, per area:
  `napkin.archive_after` (default 365d), `plans.archive_after` (default
  null), `runs.archive_after` (default 90d). `<N>d` means N days; `null`
  disables the area. An invalid value refuses only that area.
- **Liveness** is lifecycle facts: a schema-2 record is stopped only with a
  final `session_end`, or as a never-started `work seed`. An unknown
  lifecycle is never moved; a started record past the staleness window is
  INFO `possibly orphaned`.
- **`--archive-stale`** is human-only and moves unsigned `in-progress` records older than the 14-day staleness window (`stale >14d`). It is refused (exit 2) under `LMER_NONINTERACTIVE=1`, because scheduled runs must never pass it. Unsigned `complete`, `archived`, and `stop_reason: question` records are NOT moved early at 14 days — they keep the configured `runs.archive_after` retention (default 90d) even with `--archive-stale`. The only deletion is a stale `.new-*` orphan.
- Inside a session every applied change is one event in the caller's own
  record; from an operator shell the per-change lines go into the commit
  body. See the unattended recipe in
  [RUN-STATE.md](./RUN-STATE.md#running-the-cleaner-unattended-recipe).
- **Napkin choices:** the bare `napkin/` directory and a separately mounted
  napkin repository are report-only (the former has no mirror at the
  work-repo root; the latter's archive is its own commit).

### Knowledge index (`work knowledge index`)

`work knowledge index [--check] [--org NAME]` generates
`_knowledge/<org>/INDEX.md` from the pages beneath the org: one line per page
(title, relative link, last git-touch date), grouped by topic. A generated
index starts with the `lmer:knowledge-index:generated` marker; an existing
index without it is hand-written and is never overwritten (reported and
skipped). A plain run rewrites stale generated indexes in place; `--check`
writes nothing and exits 1 when any is out of date, 0 otherwise. `--check`
compares everything except the per-line git date, so committing the
regenerated index does not make it stale at once. An unknown `--org` exits 2.
Neither mode commits — the caller commits.

### Adopting and migrating a work repo (`work adopt` / `work migrate`)

Both verbs are **operator-shell** verbs: they run from a work-repo checkout
with no session env, are exempt from the session-uid gate, and still declare
their write scope to the write-attribution journal. Both are **dry runs by
default** and print the full plan; `--apply` performs it in ONE commit. Exit
codes: `0` success (or a dry run); `1` a refusal before anything changed, or a
failed push after the commit was made locally (the message says which); `2` a
usage error. After a successful `work migrate --apply` the schema-tier
validator runs over the whole tree and prints its full report, but only
ERRORs under the paths this run migrated (the project dir, or the instance
surfaces and `_lmer.yaml`) make the exit code `1` — another project still
awaiting its turn does not fail this one. The commit stands regardless;
`work adopt` does not run the validator.

**`work adopt <host>/<project> <shortname> [--apply] [--compat-link]
[--description TEXT] [--remote URL]... [--force]`** names a host bucket and
registers it. It resolves the bucket, checks the shortname and the registry,
shows the SCHEMA-tier fix list (the tree is leaving the lenient legacy tier),
bootstraps `_lmer.yaml` through the writer if the tree has none, writes the
registry entry, and `git mv`s the directory to `<shortname>/`. `--compat-link`
leaves a relative symlink at the old path (INFO); `--description` sets the
registry entry's description; `--remote` may repeat; `--force` adopts despite
schema-tier ERRORs in the fix list, carrying them into `<shortname>/` as they
are. It does not rename the bare areas inside — that is `work migrate`.

**`work migrate <project> [--apply] [--compat-link]`** moves one registered
project's bare areas to their schema names (`runs/` → `_runs/`, `specs/` →
`_specs/`, and the rest), nests each legacy run dir under its first session id,
lifts non-`project` memories to the instance scope, re-points the `_specs/`
and `_plans/` entries in place (keeping their dates), and folds the pre-A1
plain-session groups (`chat-.`, `chat-<repo>`, `chat-<repo>.git`) into the
bare taskdef group — only the `slug:` scalar is rewritten, and a folded
record's `_specs/` entries are re-registered under its new label with their
dates kept. A fold destination that already exists is never overwritten: in a
schema-form `_runs/` it is reported and that record skipped; while a legacy
`runs/` dir is still being nested, it is a blocker that refuses the whole
migration. It is idempotent: a re-run is a no-op. The migration
refuses while any record it would move is live: finish or sign out that
session, or for a stale record that never signed out run `work housekeep
--archive-stale`. `--compat-link` leaves a relative symlink at each old bare
path (never inside `_runs/`) and is refused with `--instance`.

**`work migrate --instance [--apply]`** moves the instance surfaces
(`agent-files/claude` → `_agents/claude`, `mirrors` → `_agents/mirrors`,
`taskdef/` → `_taskdef/`; `napkin/` stays where it is, with a note, because
no release reads `_napkin/` yet) and folds a standalone
`sources.yaml` into `_lmer.yaml sources:` through the writer, removing the
file in the same commit. Each legacy entry goes through the container
loader's own rules (same-host trust rule against `LMER_WORK_REPO`, else the
work repo's `origin`), keeping its transport spelling; a key the manifest
already declares keeps the manifest entry, with one warning. The version
floor is the first release carrying #370: both the dry run and the apply
refuse unless the running release reads the manifest `sources:` tier.
**Deploy #370 fleet-wide before applying the instance fold**, because removing
`sources.yaml` switches declared sources off on any host still running a
pre-#370 release. `--instance` and `<project>` are mutually exclusive.

The `lmer-schema migrate` preview (schema 1 → 2) lists any plain-session
groups it cannot carry over as `Directory move:` lines and as blockers, each
naming `work migrate <project>`; `--apply` refuses while they remain.

### Troubleshooting

#### Troubleshooting: containers hit the PID cap (cgroup-v1 pids leak)

**Symptom.** During a long-running session the in-container shell suddenly can't fork: every shell-out fails with `Resource temporarily unavailable` (`EAGAIN`) at `fork()`. `bash`/`echo`/`pwd` return exit code 1 with no output, thread-spawning programs panic, and the failure is silent until it happens — actual process activity inside the container is normal.

**Cause.** A kernel-level counter-accounting bug in the **cgroup v1 pids controller** on older kernels (notably the RHEL 8 / `4.18.0-*.el8` line). Every `fork()` charges the cgroup's pids counter; the counter is supposed to decrement when the task exits, but on these kernels a fraction of short-lived child exits are never refunded. LMER sessions fork-exec heavily (every `gate-check`/`gate-commit` runs pytest and pre-commit, plus per-task `git`/`gh`/`jq`/`uv`/`ruff` shell-outs), so phantom entries accumulate. When phantom + real reaches the container's `--pids-limit`, the kernel rejects every further `fork()` even though the real process count is tiny.

You can confirm it from inside or outside the container:

```bash
cat /sys/fs/cgroup/pids/pids.current   # e.g. 511
cat /sys/fs/cgroup/pids/pids.max       # e.g. 512  -> at the cap
podman top <container-id> -ef          # but only a handful of real processes
```

A large gap between `pids.current` and the real process count is phantom accumulation.

**This is a host-kernel issue, not a container-image one.** Containers share the host's kernel — the image LMER builds has no kernel of its own — so both the buggy accounting and the `--pids-limit` enforcement live in the **host** kernel's cgroup controller. That is why the permanent fix (below) is a host action, and why LMER's lever is the launch-time cap.

**Immediate recovery (no restart, preserves in-flight work).** Bump the live container's cap (path depends on the host's cgroup layout); the very next `fork()` succeeds and the session resumes:

```bash
CID=<container-id>
# Rootless/cgroup-v2 user slice or container cgroup pids.max (example cgroup v1 path):
sudo sh -c "echo 4096 > /sys/fs/cgroup/pids/*/libpod-$CID*/pids.max"
```

**Mitigation (LMER-side, out of the box).** Raise the cap LMER launches with via `LMER_PIDS_LIMIT` so new sessions start with more headroom — for example in your `.env`:

```bash
LMER_PIDS_LIMIT=4096   # or -1 for unlimited on badly-leaking hosts
```

This raises the bound but does not fix the leak itself — a high-enough fork rate over a long-enough session can still reach any finite cap. `-1` removes the cap entirely (at the cost of losing the fork-bomb safety bound).

**Permanent remedy (host-side).** The cgroup-v1 pids-controller leak is fixed in newer kernels, and the controller is rewritten in **cgroup v2**, where the bug does not occur. Either eliminates the need for the workaround:

- **Upgrade the host kernel** to a patchlevel where the leak is fixed.
- **Switch the host to cgroup v2** (RHEL 8 supports it but defaults to v1): boot with `systemd.unified_cgroup_hierarchy=1` and reboot. Coordinate this — it affects every container on the host.

Both are host-infrastructure changes (they require a reboot and validation against other workloads on the box) and cannot be shipped by LMER itself. Until one is in place, `LMER_PIDS_LIMIT` plus the live-bump recovery above keep sessions working regardless of host kernel.

### Review-Thread Resolution (gitlab-review / github-review)

Thread resolution is the reviewer's verified sign-off (Thread Resolution
Policy, `rules/git.md`): the author of a fix replies with what changed and
the commit SHA and leaves the thread open; only the reviewer — a human, or
a review session that verified the fix — resolves it.

**Resolution guard.** `gitlab-review ... --resolve-thread` and
`github-review ... --resolve-thread` refuse to run (exit 1, no API call)
when `LMER_TASK` is set to anything other than `review` — that includes
develop, followup, masterplan, and chat sessions, deliberately: a session
that fixed the code must not sign off on its own fix. The refusal message
names the workaround: a human resolves in the web UI, or runs the CLI from
a host shell where `LMER_TASK` is unset. There is no override flag.

**GitLab resolvability.** The `gitlab-review --resolve-thread` eligibility gate
follows GitLab's own `resolvable` fact instead of classifying threads by whether
they are inline. This includes non-diff `DiscussionNote` discussions when GitLab
marks the discussion resolvable. Standalone individual notes that advertise no
resolved state are still refused before a write. Resolution uses GitLab's
discussion-level REST endpoint. The aggregate `--info` provenance counts remain
structural: standalone `individual_note` objects are not counted as discussion
threads.

**Thread provenance in `--info`.** Both CLIs render a "Threads" block —
total / unresolved / resolved counts and a per-account resolver breakdown —
and carry the same data under a `thread_provenance` key in `--json`.
gitlab-review additionally flags threads whose resolution predates the MR's
head commit ("resolved before the latest change"); github-review cannot
(the GitHub GraphQL schema exposes no resolution timestamp), so it reports
counts and resolvers only, and derives `blocking_discussions_resolved` from
the fetched thread data instead of hardcoding it. When a page cap truncates
the thread walk, the block says "counts partial — page cap" rather than
presenting partial counts as totals. The block is advisory: `--info` never
fails on provenance findings.
