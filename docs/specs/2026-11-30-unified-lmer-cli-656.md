# Spec & Rollout Plan — `#656`: Unified `lmer` CLI, Standalone Packaging & Gate Fixes

- **Tracking issue**: #656
- **Wave 1 bundled issues**: `#345`, `#378`, `#485`, `#178`, `#330`, `#411`, `#560` (Part 1), `#400`, `#742`
- **Audiences**: `lmer` contributors, host operators (`pip install lmer` / `uv tool install lmer`), and agent sessions running inside containers or on the host.
- **Status**: Approved by the operator (2026-11-30)

---

## 1. Terms & Execution Contexts

- **Host mode**: `lmer` running directly on an operator's workstation (neither `CLAUDE_CONTAINER=true` nor `/etc/container-environment` is present).
- **Container mode**: `lmer` running inside an `lmer` session container (`CLAUDE_CONTAINER=true` or `/etc/container-environment` exists).
- **Developer mode**: Running from an editable `lmer` git checkout where `repo_root_path()` finds `pyproject.toml`.
- **Installed mode**: Running from a built wheel (`pip install lmer` / `uv tool install lmer`) with no `/Agents/global` checkout.
- **Lmer-configured repo** vs. **Stranger repo**: An `lmer`-configured repo is either the `lmer` repository itself or a repo carrying its own non-provisioned `AGENTS.md` / lmer config (`AGENTS.md`, `.lmer/`, `.lmer-provisioned-docs`; a bare `rules/` directory is not lmer config); a stranger repo is an external repo lacking lmer's `AGENTS.md`/`rules/` or `.pre-commit-config.yaml`.
- **Quiet shim**: A thin legacy entry point (`[project.scripts]` or `bin/*`) forwarding to `lmer <group> <verb>` with zero stderr warning noise during the migration window.

---

## 2. Decision Register

| ID | Topic | Decision | Source |
| --- | --- | --- | --- |
| **D1** | Session launch vs. subcommands | `lmer run <task> [target...]` is the canonical session launcher; `lmer <task> [target...]` stays as a fallback/compat shim for non-reserved task names during transition. | operator (2026-11-30 Q1) |
| **D2** | Command tree | Unified 32-command `lmer <group> <verb>` tree across `Core`, `Gate`, `Work & Schema`, `Forge`, `Session`, `Chat`, and hidden `Internal`. | operator (2026-11-30 Q2) |
| **D3** | Resource packaging | Keep top-level repo layout in git (`AGENTS.md`, `rules/`, `taskdef/`, `prompts/`, `agent-files/`, `hooks/`, `libexec/`, `lmer-docs/`), bundle into the wheel at build time, and resolve via one `lmer_cli.resources` helper (`LMER_RESOURCES_DIR` → dev checkout → installed wheel `importlib.resources`). | operator (2026-11-30 Q3) |
| **D4** | Shell scripts in `bin/` | Port all 7 shell tools (`target-{switch,exec,logs}`, `claude-status`, `chrome-agent-launch`, `lmer-reset`, `doctor`) to Python under `lmer`; keep only the 15-line `#!/bin/sh` `lmer-git-askpass` helper (resolved via `lmer_cli.resources` because `GIT_ASKPASS` takes no args). | operator (2026-11-30 Q4) |
| **D5** | Host vs. container & `.env` | One uniform `lmer` CLI everywhere. Outside containers, verbs needing operator config read only their scoped keys from `~/.lmer/.env` (`LMER_PUSH_ALLOW_LIST` for `lmer gate push` & `.git/hooks/pre-push`; `GITLAB_*`/`GITHUB_*` for `lmer gitlab`/`github`), exports win, `LMER_ENV_ISOLATED=1` honored. Inside containers, `~/.lmer/.env` is never consulted for push grants. | operator (2026-11-30 Q5) |
| **D6** | Shims & deprecation | Quiet shims through migration → stderr deprecation warnings in a follow-up release (never on `--json`, `statusline`, or `git-askpass`) → remove after a deprecation window. | operator (2026-11-30 Q6) |
| **D7** | Startup latency | Thin stdlib-only lazy dispatcher (`lmer_cli.main:main`) + import-isolation guard test; keep `ask_channel.bus`'s `requests` as-is (clean subcommand boundaries keep future Rust hot-path rewrites straightforward). | operator (2026-11-30 Q7) |
| **D8** | Scope & closures | Fold the 8 remaining gate-bypass fixes (`#345`, `#378`, `#485`, `#178`, `#330`, `#411`, `#560` Part 1, `#400`) + `#742` into Wave 1; verify & close the 6 already-landed issues (`#107`, `#165`, `#188`, `#196`, `#484`, `#568`) in Wave 0. | operator (2026-11-30 Q8) |

---

## 3. Complete Entry-Point & Caller Inventory

### 3.1 All 32 Unique Entry Points (`17` in `bin/` + `18` in `[project.scripts]` − `3` duplicates)

| Group | New `lmer` command | Current entry point(s) | Current impl | Caller files in repo |
| --- | --- | --- | --- | --- |
| **Core** | `lmer run <task> [target...]` | `lmer` (default) | Python (`lmer_cli.cli`) | Top-level |
| | `lmer build` / `follow` / `platform` | `lmer build\|follow\|platform` | Python (`lmer_cli.cli`) | Existing subcommands |
| | `lmer ctl …` | `lmer-ctl` | Python (`lmer_platform.ctl`) | 54 files (1 taskdef, 11 docs, 21 src, 19 tests, 2 root) |
| | `lmer doctor` | `bin/doctor` | Bash (689 L) → **port** | 14 files (4 agent-files, 2 docs, 3 src, 5 tests) |
| | `lmer reset` | `bin/lmer-reset` | Bash (138 L) → **port** | 2 files (1 docs, 1 test) |
| **Gate** | `lmer gate check` | `bin/gate-check` | Python | 71 files (5 taskdef, 4 agent-files, 1 hook, 1 rule, 15 docs, 9 src, 34 tests, 2 root) |
| | `lmer gate commit` | `bin/gate-commit` | Python | 41 files (6 taskdef, 4 agent-files, 3 hooks, 1 rule, 12 docs, 3 src, 10 tests, 2 root) |
| | `lmer gate push` | `bin/gate-push` | Python | 51 files (3 taskdef, 4 agent-files, 4 hooks, 1 rule, 12 docs, 7 src, 18 tests, 2 root) |
| | `lmer gate checkpoint` | `bin/gate-checkpoint` | Python | 3 files (1 docs, 2 tests) |
| | `lmer gate release-guard` | `lmer-release-guard` | Python | 11 files (3 taskdef, 3 docs, 2 src, 2 tests, 1 root) |
| **Work** | `lmer work …` | `work` + `bin/work` | Python + bash shim | 96+ mentions in taskdefs/rules/commands; 6 `bin/work` tests |
| | `lmer schema …` | `lmer-schema` | Python | 53 files (10 docs, 20 src, 22 tests, 1 root) |
| **Forge** | `lmer gitlab review …` | `gitlab-review` + `bin/gitlab-review` | Python + bash shim | 37 files (6 taskdef, 3 agent-files, 4 hooks, 1 rule, 4 docs, 8 src, 9 tests, 2 root) |
| | `lmer gitlab pipeline …` | `bin/gitlab-pipeline` | Python | 9 files (1 taskdef, 3 docs, 1 src, 4 tests) |
| | `lmer github review …` | `github-review` + `bin/github-review` | Python + bash shim | 26 files (4 taskdef, 2 agent-files, 4 hooks, 1 rule, 4 docs, 3 src, 6 tests, 2 root) |
| **Session** | `lmer signal …` | `lmer-signal` | Python | 87 files (6 taskdef, 5 hooks, 17 docs, 25 src, 32 tests, 2 root) |
| | `lmer ask …` | `lmer-ask` | Python | 30 files (1 agent-file, 3 hooks, 1 libexec, 3 docs, 11 src, 10 tests, 1 root) |
| | `lmer session end` | `lmer-end-session` | Python | 8 files (1 docs, 4 src, 2 tests, 1 root) |
| | `lmer session spawn` | `bin/spawn-harness` | Bash shim → Python | 40 files (1 agent-file, 5 hooks, 1 libexec, 8 docs, 12 src, 12 tests, 1 root) |
| | `lmer target exec` | `bin/target-exec` | Bash (55 L) → **port** | 13 files (1 taskdef, 1 agent-file, 3 docs, 4 src, 3 tests, 1 root) |
| | `lmer target logs` | `bin/target-logs` | Bash (49 L) → **port** | 7 files (1 taskdef, 1 agent-file, 2 docs, 2 src, 1 test) |
| | `lmer target switch` | `bin/target-switch` | Bash (11 L) → **port** | 13 files (1 taskdef, 1 agent-file, 3 docs, 6 src, 2 tests) |
| | `lmer chrome launch` | `bin/chrome-agent-launch` | Bash (64 L) → **port** | 8 files (2 agent-files, 2 hooks, 2 docs, 2 tests) |
| **Chat** | `lmer slack …` | `lmer-slack` | Python | 17 files (1 taskdef, 1 agent-file, 1 hook, 2 docs, 8 src, 3 tests, 1 root) |
| | `lmer slack listener` | `lmer-slack-listener` | Python | 9 files (5 docs, 3 src, 1 root) |
| | `lmer slack connector` | `lmer-slack-connector` | Python | 7 files (2 docs, 3 src, 1 test, 1 root) |
| | `lmer matrix bridge` | `lmer-matrix-bridge` | Python (`[matrix]` extra) | 26 files (4 docs, 11 src, 8 tests, 3 root/docker) |
| | `lmer matrix listener` | `lmer-matrix-listener` | Python | 8 files (4 docs, 2 src, 1 test, 1 root) |
| | `lmer matrix connector` | `lmer-matrix-connector` | Python | 7 files (2 docs, 3 src, 1 test, 1 root) |
| **Internal** *(hidden)* | `lmer internal supervisor` | `lmer-supervisor` | Python | 18 files (2 libexec, 5 docs, 7 src, 3 tests, 1 root) |
| | `lmer internal pipe` | `lmer-pipe` | Python | 7 files (1 taskdef, 1 docs, 2 src, 2 tests, 1 root) |
| | `lmer internal statusline` | `bin/claude-status` | Bash (27 L) → **port** | 4 files (1 agent-file, 1 hook, 1 docs, 1 test) |
| | `lmer internal git-askpass` + bundled `lmer-git-askpass` `#!/bin/sh` | `bin/lmer-git-askpass` | POSIX sh (15 L) → **keep thin sh** | 4 files (2 taskdef, 1 docs, 1 test) |

### 3.2 Hard-Coded `/Agents/global` Footprint (107 files total)

`taskdef/` (7), `agent-files/` (10), `hooks/` (17), `libexec/` (5), `rules/` (1), `docs/` (19), `src/` (12), `tests/` (29), `bin/` (5), plus `AGENTS.md` and `Containerfile`.

---

## 4. Technical Design

### 4.1 Thin Lazy Dispatcher & Startup Budget (`src/lmer_cli/main.py`)
- `lmer = "lmer_cli.main:main"` in `pyproject.toml`.
- `lmer_cli/main.py` imports stdlib only (`importlib`, `sys`, `typing`).
- Static route maps dispatch single-level verbs (`run`, `build`, `follow`, `platform`, `ctl`, `doctor`, `reset`, `work`, `schema`, `signal`, `ask`, `slack`) and two-level `(group, verb)` pairs (`gate`, `gitlab`, `github`, `session`, `target`, `chrome`, `matrix`, `internal`) lazily via `importlib.import_module`.
- Unknown non-flag first arguments fall through to `lmer_cli.cli:main(argv)` for `lmer <task> [target...]` compatibility (**D1**).
- Guard test asserts importing `lmer_cli.main` never imports `lmer_cli.cli`, `requests`, `fastapi`, `yaml`, `dotenv`, or `mautrix` (**D7**).

### 4.2 Resource Packaging & Resolution (`src/lmer_cli/resources.py`)
- `resources_root()` resolves in order: `LMER_RESOURCES_DIR` → `repo_root_path()` → `importlib.resources.files("lmer_resources")` → legacy `/Agents/global`.
- `setup.py` `build_py` hook copies `AGENTS.md`, `rules/`, `taskdef/`, `prompts/`, `agent-files/`, `hooks/`, `libexec/`, `lmer-docs/`, and `bin/lmer-git-askpass` into `build/lib/lmer_resources/` at wheel build time while keeping top-level git layout intact and preserving executable permissions and `setuptools==84.0.0` metadata compatibility (**D3**).

### 4.3 Host vs. Container Split & Scoped `~/.lmer/.env` Fallback (**D5**)
- `is_in_container()` detects `CLAUDE_CONTAINER == "true"` or `/etc/container-environment`.
- `host_env_fallback(keys)` reads ONLY the caller's requested keys from `lmer_state_dir() / ".env"` when NOT in container and `LMER_ENV_ISOLATED` is unset/falsy, without overriding already-exported env vars or polluting `os.environ`.
- Consumed by `lmer gate push` + `hooks/install.sh` `pre-push` (`LMER_PUSH_ALLOW_LIST`), and by `lmer gitlab` (`review`, `pipeline`) / `lmer github` (`GITLAB_*` / `GITHUB_*` / `GH_TOKEN*`).
- The forge fallback is opted into at those CLI entry points only (`lmer_cli.tokens.enable_host_env_fallback()`). Other users of the shared token helpers (the platform daemon's MR-activity poller, the CI baseline) read the exported environment alone, so the daemon's `.env` model (#467) is unchanged. `LMER_*` keys are never taken from the file by the forge CLIs.
- The state directory has no environment override (`host_env_fallback(state_dir=...)` is the test seam), and `LMER_ENV_ISOLATED` is parsed with the launcher's `get_bool_env`.

### 4.4 Wave 1 Gate-Bypass Fixes (`#345`, `#378`, `#485`, `#178`, `#330`, `#411`, `#560` Part 1, `#400`, `#742`)
1. `#378`: `GateSystem.__init__` resolves `project_root` via `git rev-parse --show-toplevel` (falling back to `Path.cwd()` outside git repos).
2. `#345` + `#485`: `check_documentation` enforces `AGENTS.md`/`rules/*` only for `lmer`-configured repos (`AGENTS.md` waiver respected), and `provision_documentation` unions `.lmer-provisioned-docs` instead of overwriting.
3. `#178`: `check_tests` maps `pytest` exit `5` (`NO_TESTS_COLLECTED`) to `SKIPPED` when no Python project markers or `tests/**/*.py` exist.
4. `#330` + `#411`: `check_precommit` returns `SKIPPED` when `.pre-commit-config.yaml` is absent (covers `gate check`, `gate commit`, and `gate push`).
5. `#560` Part 1: `lmer gate push --bypass` skips the working-tree commit-gate checks with a warning, but still runs the secret and permission scans (the last scan before data leaves the machine), and strictly preserves `LMER_PUSH_ALLOW_LIST`, refspec safety, and `--force-with-lease` explicit operator approval.
6. `#400` (partial): the secret heuristic exempts whole-value parameter expansions whose substituted word is empty or itself an indirection (`${VAR}`, `${VAR:-}`, `${VAR:-$OTHER}`, `${VAR:+$OTHER}`, `${VAR:?msg}`) and `$(...)` command substitutions, without skipping literal secret format scans. A literal word (`${VAR:-SETME}`, `${VAR:+literal}`) stays flagged, and positional parameters (`$1`…`$9`) are not handled; those remain open on #400.
7. `#742`: `venv_bootstrap._console_script_python` falls back past `#!/bin/sh` trampoline launchers to the owning venv's `python3`.

### 4.5 Shims & Deprecation Lifecycle (**D6**)
- Quiet shims on all `[project.scripts]` entries and thin `bin/*` shims through Waves 1–4.
- Follow-up release enables stderr deprecation warnings on legacy names (suppressed on `--json`, `statusline`, and `git-askpass`), followed by shim removal.

---

## 5. Rollout Waves & Verification

- **Wave 0**: Verify & close `#107`, `#165`, `#188`, `#196`, `#484`, `#568` on GitLab (keep `#642` and `#560` open).
- **Wave 1**: `lmer_cli.main`, `lmer_cli.resources` + wheel bundling, `lmer gate *`, host `.env` fallback, and all 8 gate-bypass fixes + `#742`.
- **Wave 2**: Wire remaining Python commands (`work`, `schema`, `gitlab`, `github`, `ctl`, `signal`, `ask`, `session`, `slack`, `matrix`, `internal supervisor|pipe`) + host `.env` forge tokens.
- **Wave 3**: Port all 7 bash tools (`target-*`, `claude-status`, `chrome-agent-launch`, `lmer-reset`, `doctor`) + bundled `lmer-git-askpass`.
- **Wave 4**: Migrate internal `/Agents/global` and legacy command references across `src/`, `hooks/`, `libexec/`, `taskdef/`, `agent-files/`, `rules/`, `AGENTS.md`, `Containerfile`, `docs/`, and tests; build standalone wheel & verify inside a clean venv without `/Agents/global`; push via `lmer gate push` and open single MR targeting `prep-release`.
  - **Status in the first MR**: `src/`, `hooks/`, `rules/`, `AGENTS.md` and docs are migrated and the standalone wheel is verified. The `/Agents/global` and legacy command references in `taskdef/`, `agent-files/`, `libexec/` and `Containerfile` are deferred (the shims keep the old names working); they stay tracked on #656.
