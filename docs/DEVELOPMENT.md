# Development Conventions

Design decisions and code conventions for working on lmer itself (`src/`,
`libexec/`, `bin/`). This is contributor-facing documentation; for operating
lmer, start at [INDEX.md](./INDEX.md). Add new decisions as dated sections so
the rationale survives the people who made them.

## Working on lmer itself

Clone the repository and build from source:

```bash
git clone https://github.com/lmer2/lmer ~/Agents/global
cd ~/Agents/global

# Container workflow (FIPS-compliant)
make build   # Build the container image
make lmer ARGS="chat https://github.com/org/repo"  # Run lmer with Claude in a fresh container
make test    # Run tests locally
make help    # See all targets

# Or a local Python environment
uv sync
uv run pre-commit install

# An editable install of the lmer CLI from this checkout
uv tool install -e lmer --from .
```

To build the session image from a checkout instead of pulling it from GHCR
(also the fallback when GHCR is unreachable), run
`lmer build --local <checkout>`. Override the pull source with
`LMER_REGISTRY=<host>/<path>` for a self-hosted registry.

**Path note:** `~/Agents/global` is the conventional host checkout location.
Hooks and scripts inside the container refer to `/Agents/global`, the
**in-container** mount path that lmer populates at start. You do not need to
create `/Agents/global` on the host.

### Rules outside lmer

lmer appends [AGENTS.md](../AGENTS.md) to the agent's system prompt
automatically ([libexec/claude-runner.sh](../libexec/claude-runner.sh)); it
points the agent at [rules/](../rules/), split by topic (git, testing,
code-quality, security, documentation, ci-cd, dependencies). For a standalone
`claude` session, pass the file yourself:

```bash
claude --append-system-prompt-file ~/Agents/global/AGENTS.md
```

User-specific additions go in `~/.lmer/AGENTS.md`; the runner appends it after
the workspace config.

Optional host shortcuts for reading rules and running pre-commit (`rgr`,
`rgrpc`, `pc`, `rgr-<topic>`) are installed by `hooks/install.sh`; see
[hooks/README.md](../hooks/README.md). They are not installed in containers.
Inside a session, use the `/rgr` slash command or
`cat /Agents/global/rules/*.md`.

### Releasing

Releases go to [PyPI](https://pypi.org/project/lmer/) through the `release`
taskdef and an SSH-signed `v*` tag on the GitHub mirror. The flow, signing
model and error paths are in [RELEASE-FLOW.md](./RELEASE-FLOW.md). The
one-time repository and PyPI setup is in
[RELEASE-PROD-SETUP.md](./RELEASE-PROD-SETUP.md).

### The control UI in release distributions

Release wheels and sdists carry the platform's built web UI, so a PyPI install
runs the platform with no clone and no Node (issue 798). Three pieces, all run
by CI (GitLab `build-package`, the GitHub release workflow's `build` job):

- `uv run --frozen --no-dev python ci/build_ui_bundle.py`, before `uv build`.
  It fetches the same checksum-pinned Node as `lmer platform setup-ui` into a
  temporary directory, builds a temporary copy of `web/`, and installs the
  result into `ui-bundle/` (git- and docker-ignored) with a stamp,
  `lmer-ui-bundle.json`, holding the project version, the bundle digest and
  the digest of the `web/` sources it was built from (everything but
  `node_modules/`, `dist/` and the test suite's `.test-deps.lock`). npm and
  vite see only an allow-listed environment (PATH, HOME, proxy and CA
  variables) with `NODE_ENV=production`, so the caller's environment cannot
  change the bytes. It needs nodejs.org and the npm registry reachable. It never
  touches `~/.lmer`, `web/node_modules` or `web/dist`.
- `setup.py` packages `ui-bundle/` into the wheel as `lmer_resources/ui/`
  only when the stamp is for the version being built, the files match the
  stamp's digest, and, where `web/` is present, the stamp's sources digest
  is this tree's `web/`. It clears the build directory's previous copy first,
  so a reused `build/lib` cannot keep an old UI. The sdist command applies
  the same check and leaves a refused bundle out; `MANIFEST.in` grafts an
  accepted one in, so a wheel built from the sdist (which has no `web/`)
  needs no Node. A checkout, editable or developer install therefore never
  carries a UI that was not built from exactly its own tree, and with none it
  uses `setup-ui` as before.
- `python ci/check_dist_ui.py dist/`, after `uv build`, fails when the wheel
  or the sdist lacks the UI, its licence notice or a stamp matching its
  version and digest, or when the two carry different UIs. `--expect
  <digest>` also fails on any other digest. It prints the digest; the release
  run compares it with the UI it leak-scanned
  ([RELEASE-FLOW.md](./RELEASE-FLOW.md) leg 2, steps 3a and 6a).
  `python ci/build_ui_bundle.py --print-digest <dir>` prints a bundle's
  digest without building.

Running the first and then `uv build` on an unchanged tree gives the wheel CI
would publish; two builds of one tree give the same digest. Change or pull
`web/` after that and the bundle is refused until you run the build again.

**Licences.** `web/bundled-packages.js`, a vite plugin that does nothing
unless `LMER_UI_PACKAGES_OUT` names a file, records which npm packages end up
in the bundle. The build writes `THIRD-PARTY-LICENSES.txt` into the bundle
from that list: per package its version, the licence it is used under, its
source repository and its own licence and NOTICE files. Helpers the build
tools inject (vite's preload helper and modulepreload polyfill, the commonjs
helpers vite bundles, plugin-vue's export helper) are credited to vite and
`@vitejs/plugin-vue`. It fails on a package whose licence is not in
`ci/ui-licence-allowlist.json`, that ships no licence file (a NOTICE is
copied but does not count; a licence or NOTICE file named like code, `.js`,
`.mjs`, `.cjs` or `.wasm`, is not read), on an injected module it cannot
credit, on any web worker (a `?worker`, `?sharedworker` or `?worker_file`
import, inline or not: vite bundles workers in a build the hook does not run
in), and on emitted code it did not see as a chunk. That file holds the
accepted licences; the elections for dual-licensed packages (dompurify as
Apache-2.0; elkjs as EPL-2.0 with its upstream tags as the source and the
copyright lines minification strips); and overrides for a package that
declares no licence. Elections and overrides are keyed by name and version,
and an election names the expression it was made for, so a bump, or another
package declaring the same expression, fails until it is looked at. A web dependency that brings in
anything else is a reviewed change to that file. The package's own licence
metadata stays Apache-2.0: it describes lmer's code, and the notice ships
inside the package.

## Structured records: stdlib dataclasses; pydantic only at the FastAPI wire boundary

**Decision (2026-07-15):** internal structured records use stdlib
`@dataclass` (frozen where the record is registry- or config-like). Pydantic
models are used only where FastAPI requires them for request/response
validation (`_InputBody` / `_OutputResponse` in `src/lmer_cli/supervisor.py`)
— do not introduce pydantic for internal data structures.

Rationale:

- **Pydantic is not a declared dependency.** It arrives transitively via
  `fastapi`. Using it for internal records would silently promote a
  transitive dependency into a load-bearing one without buying anything.
- **There is nothing to validate.** Pydantic earns its keep parsing untrusted
  external data into typed objects. lmer's internal records (harness
  registry, gate results, review findings, dispatch lanes, slack sessions)
  are constructed from literals or already-validated values. Structural
  guarantees live in tests — e.g.
  `tests/test_harness.py::TestRegistryShape` — which also pin properties no
  type system expresses (naming conventions, uniqueness across entries,
  referenced files existing and being executable on disk).
- **Some modules are deliberately stdlib-only** so container-side code can
  import them cheaply in minimal contexts and no import cycles are possible.
  `src/lmer_cli/harness.py` is the canonical example.

Existing dataclass record sites: `lmer_cli/harness.py`, `lmer_cli/gates.py`,
`lmer_cli/container/dispatch_agents.py`, `gitlab_reviewer/client.py`,
`work_repo/findings.py`, `slack_chat/sessions.py`.

**How to apply:** new internal record types follow the dataclass pattern of
those modules. Reach for a pydantic model only when data crosses a validated
wire boundary — a FastAPI endpoint, or a future surface that parses untrusted
payloads.

## Changelog entries: changelog.d fragments, never the unreleased block

**Decision (2026-07-18):** unreleased changelog entries are written as
per-branch YAML fragments under `changelog.d/` (format and naming in
[`changelog.d/README.md`](../changelog.d/README.md)), not appended to
`CHANGELOG.yaml`'s `unreleased:` lists. `ctl changelog release` rolls
fragments into the version section at release time (requires ctl with
fragment support — the `feature/changelog-d` branch of
[20c/ctl](https://github.com/20c/ctl); not yet in a released ctl version).

Rationale:

- **`unreleased:` was the single most conflict-prone spot in the repo.**
  Every concurrent branch appended to the same lines, so every merge
  re-conflicted the rest of the MR queue. Fragments are one file per
  branch — the conflict class is structurally gone.
- **The YAML-canonical model is preserved.** Fragments use the same section
  vocabulary (`added`/`fixed`/`changed`/`deprecated`/`removed`/`security`)
  and roll into `CHANGELOG.yaml`, which remains the source of truth;
  text renderers like towncrier/scriv were rejected upstream for breaking
  that model.

**How to apply:** one fragment per branch, `changelog.d/YYYYMMDD-<branch-slug>.yaml`,
mapping section → list of entry strings. Entry-quality rules unchanged
(user-facing perspective; skip internal refactors/test-only/CI changes).
The gate-check Changelog check accepts a staged fragment as the changelog
update; release commits that rewrite `CHANGELOG.yaml` itself still pass.

## Manifest rewrites: ruamel.yaml round trip for `_lmer.yaml`, PyYAML everywhere else

**Decision (2026-10-07):** tool rewrites of `_lmer.yaml` — the registry
writer (#366) and its consumers `work adopt` (#367) and `work migrate`
(#368) — go through ruamel.yaml's round-trip mode, declared as a core
dependency (`ruamel.yaml>=0.19.1,<0.20`) that ONLY the manifest writer
imports. The read path — `lmer_schema.manifest`, `lmer_cli.container.sources`
and `lmer_cli.container.clone_and_exec` — stays PyYAML-only, and every other
YAML file lmer writes keeps PyYAML `safe_dump(sort_keys=False)`. The spike
that measured this (issue #365) is
`tests/test_lmer_schema_manifest_roundtrip.py` against
`tests/fixtures/plexus_manifest/commented.yaml`, on ruamel.yaml 0.19.1 and
PyYAML 6.0.3; the fixture and the test are the contract the writer inherits.

The issue's four questions, in order:

1. **Comments, blank lines, quoting, indentation.** With the configuration
   below, an unchanged document round-trips byte for byte, and each write
   the writer needs — insert an entry (`repo`/`remotes`/`description`; first,
   between two entries, appended), remove an entry (first, middle, last),
   canonicalize one `repo:` — produces exactly the intended lines and
   nothing else. The fixture covers a file header, a full-line comment above
   a top-level key, an end-of-line comment on a scalar, a comment between
   `projects:` entries, comments inside a `remotes:` list (full-line and
   trailing an item), inside `sources:` and inside `housekeeping:`, blank
   lines between sections, `'single'` and `"double"` quotes, flow mappings
   (`{repo: ...}`, `{}`, `[]`) and a long `description:`. Where it is not
   free:
   - ruamel hangs everything that FOLLOWS a scalar — its end-of-line
     comment, the blank lines after it and the full-line comments above the
     next key — on that scalar's comment token as one string. A naive
     `mapping[name] = entry` therefore lands the new entry BELOW the comment
     that annotates its neighbour (or below the blank line before
     `sources:`), and a naive `del mapping[name]` takes the next entry's
     comment, or the blank line before the next section, with it. The
     writer must relocate that remainder: on insert, everything after the
     previous leaf's end-of-line comment moves to the new entry's last
     leaf; on remove, the contiguous full-line comments directly above the
     removed key are its own and go with it, and whatever followed its last
     leaf moves back to the previous leaf (to the section key's slot when
     the first entry goes). `_insert_entry`/`_remove_entry` in the test are
     that rule measured — about forty lines, mutating ruamel's tokens in
     place because one token object can sit in two slots.
   - `null` spelling is normalized: `~` and an empty value are written back
     as `null`, SCHEMA.md's spelling (ruamel has no preserved-null type).
     The value is unchanged; this is the one line that can differ from the
     author's bytes without an edit.
   - A rewritten scalar keeps its end-of-line comment on the line at the
     column it had: ruamel pads a shorter value out to that column, and a
     value that runs past it pushes the comment to one space after.
   - Indentation is the writer's, not sniffed: `indent(mapping=2,
     sequence=4, offset=2)` is SCHEMA.md's style (list items indented under
     their key). A manifest hand-written with `- item` flush with its key is
     re-indented wholesale on its first rewrite — a one-time, lossless,
     visible diff — and keeps the tool's style from then on.

   All of it is tolerable: no comment is lost, none moves relative to the
   key it annotates. Not measured and left to #366: an entry written with no
   keys at all (`name:` / `name: {}`, a D19 repoless project named alone)
   has no leaf to carry a following comment, so the relocation needs a
   fallback to the entry's own key slot.

   Configuration: `YAML(typ="rt")`, `preserve_quotes = True` (without it
   ruamel drops quotes it deems unnecessary), the `indent` above,
   `width = 4096` (never fold a long `description:`), and a `None`
   representer that writes `null`, registered on a `RoundTripRepresenter`
   subclass so the shared class is untouched.

2. **The `schema:` int.** Round-trip mode loads a plain `1`/`2` as a Python
   `int` and writes it back unchanged — a rewrite never bumps it to
   `CURRENT_SCHEMA`; that is a migration's job — and PyYAML reads the
   result back as an int. The write sequence is `parse_manifest(text)`
   first, ruamel second: the PyYAML read path is the gate, so a NEWER int
   is refused with the §8 "upgrade lmer" `ManifestError` and `schema: true`
   by the bool trap before ruamel opens the document, and the file on disk
   is untouched byte for byte
   (`test_newer_or_bool_schema_is_refused_before_any_write`).

3. **Dependency cost.** A core dependency; not an optional extra, and not
   PyYAML with documented loss.
   - Two YAML libraries in one package is the price, and it is small:
     ruamel.yaml 0.19 is pure Python — it dropped `ruamel.yaml.clib` as a
     dependency (the C accelerator is now its own extra, and round-trip
     mode never uses it) — a 118 KB wheel, 1.3 MB installed, no dependencies of its
     own, so it carries none of the wheel-availability risk that made
     `matrix` an extra.
   - An extra would make `work adopt`/`work migrate` fail at first use for
     anyone who installed `lmer` without it. The operator-shell verbs are
     what the package install is for; an ImportError at the moment of
     adoption is a worse first impression than the stripped comments the
     issue was filed to prevent.
   - PyYAML with documented loss is what the spike was meant to rule in or
     out, and it is out: the manifest is the one file operators annotate,
     and ruamel keeps every position measured.
   - The read side costs nothing. The writer is its own `lmer_schema`
     module and the only importer; `clone_and_exec` runs standalone with
     its guarded PyYAML import and never writes the manifest. The container
     venv is `uv sync`ed from the lock, so ruamel is present there too, but
     nothing in the container imports it: the test imports all three read
     modules in a fresh interpreter and asserts no `ruamel*` module loaded,
     and checks their source for the name.

4. **Version pinning.** `ruamel.yaml>=0.19.1,<0.20` in `pyproject.toml`;
   `uv.lock` holds the exact version (0.19.1, 2026-01-02) for our own
   installs and the container image, under the usual one-week
   `exclude-newer`. The floor is the first release without the C-library
   dependency. The ceiling is deliberate and otherwise unusual in this
   file: ruamel.yaml is 0.x and each minor so far changed something
   load-bearing (0.18 removed the module-level `load`/`dump` API; 0.19
   swapped the C dependency), while patch releases within a minor have
   been safe. Raising the ceiling is a one-line bump plus
   `uv lock --upgrade-package ruamel.yaml` and a green
   `tests/test_lmer_schema_manifest_roundtrip.py` — the round-trip test is
   the real upgrade gate, so a minor that changes comment attachment fails
   in CI, not in an operator's manifest.

**How to apply:** the registry writer (#366) is one module under
`lmer_schema/` that imports ruamel at module scope and is imported by
nothing on the read path; it calls `parse_manifest` before `YAML(typ="rt")`,
uses the configuration above, implements the relocation rule (port the
test's helpers; do not import them), and writes `null` for `None`. `work
adopt` and `work migrate` stay thin consumers of that API with the
no-YAML-dump guard test spec §13.B asks for. Every other YAML file lmer
writes (run records, indexes, changelog fragments) keeps PyYAML; do not
reach for ruamel because it is now installed. Add a comment position to the
fixture before relying on it, and extend the round-trip test with the write
that needs it.

## Deferred imports: module top unless a comment says why

**Decision (2026-10-21, #544 item 1):** imports go at the top of the module.
An import inside a function is allowed only for a measured reason, written
as a comment on its first line or as a full-line comment directly above it:

```python
def serve():
    # deferred: import cost — uvicorn pulls in the web stack (65–360 ms measured), which most callers never use
    import uvicorn
```

The reason is one of three words, followed by ` — ` and the specifics:

- `cycle` — hoisting raises `ImportError` from a partially initialised
  module, on some import order. Name the modules that close the loop.
- `import cost` — hoisting adds a measured cost to an entry point that does
  not need the module. Name the cost and the entry. The yardstick used for
  the existing comments: more than 50 ms on the module alone, or 10 ms or
  more on a latency-sensitive entry (`lmer`, `work`, `lmer-signal`,
  `gate-*`, hooks, `spawn-harness`, `lmer-end-session`). Measure with
  `python -X importtime`, not wall-clock on a loaded machine.
- `optional dependency` — the module may not be installed (the `matrix`
  extra, a `try`/`except ImportError` seam), or the importing module must
  stay loadable without it (`clone_and_exec` runs standalone in the
  container).

An unbroken run of import lines in the same block shares the comment on its
first import. A blank line, a comment line or any other statement ends the
run, and the next import needs its own comment.

Imports that run at module load (top level, module-level `if`/`try`, class
bodies) and `if TYPE_CHECKING:` bodies are not deferred and need nothing.

**Hoisting a name that tests patch:** a function-local `from x import f`
looks `f` up on every call, so a test that patches `x.f` reaches it. A
module-top `from x import f` binds once and does not. When tests patch the
attribute, hoist the module (`from lmer_cli import runtime`) and call
`runtime.f(...)`.

**Enforced by** `tests/test_import_placement.py`, which names each import
that lacks a valid comment.

## Portable `bin/` gate shebangs (#560)

Developer-invoked Python scripts in `bin/` (`bin/gate-check`, `bin/gate-commit`,
`bin/gate-push`, `bin/gate-checkpoint`, `bin/gitlab-pipeline`) use
`#!/usr/bin/env python3` and call `lmer_cli.venv_bootstrap.ensure_repo_venv(__file__)`
when executed as `__main__`, instead of hardcoding
`/Agents/global/.venv/bin/python3` in shebangs (`hooks/*.py` keep the container
venv pin so workspace `.venv` mounts cannot shadow Claude hooks).

The bootstrap trusts an interpreter only after it has imported what the script
needs (`lmer_cli.gates`, or `lmer_cli.gitlab_pipeline` for `gitlab-pipeline`)
with the checkout's `src/` first on `sys.path`; a venv whose `python3` merely
exists is not enough:

1. If the interpreter that `env` found can import the probe module, the script
   runs there with no re-exec.
2. Otherwise each candidate is probed in a subprocess, in this order, and the
   script re-execs into the first that passes: the checkout's `.venv`, the main
   checkout's `.venv` (from a linked worktree), `$LMER_PYTHON` (a path, or a
   bare name looked up on `PATH`), `/Agents/global/.venv`, and the interpreter
   that owns the `lmer` console script on `PATH` (a `uv tool install --editable`
   or `pip` host install; read from the script's shebang, else the sibling
   `python3`).
3. If no candidate passes, or every exec fails, the script keeps running under
   the original interpreter and shows that interpreter's `ImportError`.

The internal `_LMER_VENV_REEXEC` guard stops a re-exec loop and is cleared
right after the re-exec, so processes a gate spawns bootstrap afresh.

## Paths built from caller input: pass the name through `store.path_component`

**Decision (2026-11-01, #659):** a session id, upload name or other
caller-supplied name that becomes a path component is validated against its
own pattern, as before, and the value the path is built from is the return
value of `lmer_platform.store.path_component(name)`.

The reason is CodeQL. Its `py/path-injection` query (CodeQL 2.27, checked
against the library source) accepts only three kinds of sanitizer:

- a comparison with a constant;
- a models-as-data barrier;
- a path normalised with `os.path.normpath`/`abspath`/`realpath`, then
  checked with `.startswith`.

A regex `fullmatch`, which is how `registry._validate_session_id`,
`uploads._PRIVATE_NAME` and `stored_name` validate, is not one of them. So
every sink downstream was reported even though nothing tainted reached it.

A model pack under `.github/codeql/extensions` does not help here. Its
API-graph paths only match calls made through an import, and these validators
are mostly called from inside their own module.

`path_component` is that normalise-and-prefix check, applied to a name joined
under a placeholder root. It raises `ValueError` unless the name is exactly
one entry of its directory. Its callers have already passed a stricter
pattern, so for them it never raises and returns the same string. For any
input that already reached those call sites, behaviour does not change. What
changes is that CodeQL sees the sink use a checked value. One related
hardening landed in the same change: `uploads._private_dir` now validates the
session id itself instead of relying on the route having done it.

Use the return value, not the argument: `name = path_component(name)`. A bare
call whose result is dropped is invisible to the analysis.

## Gate checks: a capped `details` list says what it dropped

**Decision (#597):** a gate check never shortens a `CheckResult.details`
list silently. Pass the complete list as `details` with `details_limit=N`
(and `details_keep_tail=True` for the end of captured output) and
`CheckResult` keeps the entries it shows, records `dropped`, and keeps the
complete list as `full_details` unless the check carries `full_output`,
which already holds the rest. The marker line is rendered by
`dropped_note`, not stored in `details`, because it must say whether the
rest can be found: `print_results` points at the gate-check log
(`/tmp/lmer-gate-check-<euid>/gate-check.log`, `0600` in a `0700` directory
the current uid owns, never written through a symlink) only if
`write_log_file` wrote it (`run_commit_gate` writes it first, on every run,
and the next run overwrites it), and otherwise says no log was written. The
log writes `full_details` instead of `details`, so it is where a blocked
author audits every finding in one pass, with no flag or re-run.

A critical check that fails on a capped list of findings puts the total in
its `message`, because `details` print only under `--verbose`. Python Tests
carries pytest's own summary line ("Tests failed: 1 failed, 5 passed in
0.2s") when pytest printed one, since the grepped failure lines are not a
test count; Pre-commit says how many output lines it has and that the last 15
are shown. The Documentation check lists at most four names, uncapped, and
carries no count.

Findings put in `details` or `full_details` name a location and a rule,
never the matched text: the log is a plain file under `/tmp`.
