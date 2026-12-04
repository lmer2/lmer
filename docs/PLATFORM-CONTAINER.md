# Platform Container Image

Run the orchestrator platform — the FastAPI control plane and its Vue UI —
in a container instead of installing it directly on the host. Rather than
maintaining a separate Debian image, this topology composes the minimal **`core`**
stage of `Containerfile` (OL9 FIPS + Python 3.14 + `git` + `procps-ng` +
`lmer`) with two read-only `FROM scratch` OCI overlay addons from
`Containerfile.addons`:

- **`platform`** — the prebuilt Vue control UI (`/opt/addons/platform/ui`) and
  the platform entrypoint (`/opt/addons/platform/bin/entrypoint`, setting
  `LMER_PLATFORM_UI_DIST=/opt/addons/platform/ui` and
  `LMER_INSTALL_MODE=installed`)
- **`service`** — `podman-remote` symlinked to `podman`
  (`/opt/addons/service/bin/podman`) for launching sibling session containers

Deploying or upgrading is a pull/build rather than a host Node toolchain fetch
and `lmer platform setup-ui`.

> **Status: spike.** The image builds and serves, and the invariants below
> are derived from the code that reads them, but the topology has not been
> through a full session lifecycle in anger yet. One limitation is known and
> unfixed today — see [Restart semantics](#restart-semantics-and-what-breaks-today).
> The runbook at the end is what confirms or refutes the rest.

## What this topology is

| Artifact | Builds | Contains |
|----------|--------|----------|
| `Containerfile` (`--target core`) | the **core** runtime image (`lmer:<tag>-core`) | Oracle Linux 9 FIPS base, Python 3.14, `git`, `procps-ng`, `/Agents/global/.venv` (`lmer`) — no `gh`, `glab`, `uv`, `sudo`, or agent harnesses |
| `Containerfile` (`--target base`) | the **session** image (`lmer:<tag>`) | Builds from `core-os` and adds `gh`, `glab`, `uv`, `sudo`, and session scaffolding — what agents work in |
| `Containerfile.addons` (`--target platform`) | the **platform** OCI overlay (`lmer-addon-platform`) | Prebuilt Vue UI bundle (`/ui`) and container entrypoint (`/bin/entrypoint`), depending on the `service` addon (`podman-remote`) |

Against a bare-host install, the difference is only in how the platform
itself is deployed:

- **Bare host** — from a checkout, `uv tool install --force --from . lmer`,
  then `lmer platform setup-ui` (it needs the checkout's `web/` sources, which
  the PyPI package does not ship; it fetches a pinned Node into `~/.lmer/platform/node`, builds `web/`,
  installs the bundle to `~/.lmer/platform/ui`), then `lmer platform run`.
- **Containerized (`lmer platform --container`)** — launches the `core` image
  with `--mount=type=image` overlays for `service` and `platform` and
  `--entrypoint /opt/addons/platform/bin/entrypoint`, serving the prebuilt UI
  (`LMER_PLATFORM_UI_DIST=/opt/addons/platform/ui`, preferred over any
  state-dir copy by `lmer_platform.ui_build.dist_dir`).

Everything else is unchanged: the same state directory, the same session
images, the same `lmer` invocations. The platform in a container still
starts sessions as ordinary containers **beside** itself — never nested.

## Quick start

```bash
# 1. Start the platform in its container (auto-builds/pulls core + service + platform addons)
lmer platform --container

# See the exact `podman run` command and diagnostic notes without running it
lmer platform --container --print

# Build the core image and addons explicitly if you prefer doing it ahead of time
lmer build --variant core --addon platform --addon service
```

`lmer platform --container` (`src/lmer_platform/container_run.py`) derives the
host `$HOME`, uid/gid, and Podman socket, resolves the `core` image plus the
`service` and `platform` overlays, and launches or prints the `podman run`
invocation with every host invariant encoded. Useful flags include `--foreground`,
`--detach`, `--image <ref>`, `--name <name>`, `--socket <path>`,
`--mount-ro <path>`, `--mount-rw <path>`, `--env <NAME>`,
`--runtime-arg <ARG>`, `--no-build`, `--addon-pull <policy>`, `--local <path>`,
`--release-channel <channel>` ([Running next-release](#running-next-release)),
and `-n`/`--print` (plus `-- <platform-args>` for passthrough subcommands such
as `status`, `secret`, or `run --bind 0.0.0.0`).

## The path-identity invariant

**The platform container's `$HOME` must be the host's `$HOME`, and
`$HOME/.lmer` must be bind-mounted at that identical absolute path.**

This is the one rule the whole topology stands on. The reason:

1. `lmer_cli.runtime.lmer_state_dir()` is literally `Path.home() / ".lmer"`
   (`src/lmer_cli/runtime.py:37`). There is no environment override, and
   that is deliberate — see below.
2. When the containerized platform spawns a session it runs `lmer`, and
   that `lmer` builds `podman create -v <host-path>:<container-path>` argument
   lists from paths it derived from `Path.home()`.
3. Those `-v` arguments are resolved by the **host's** Podman service, over the
   mounted socket. The host has never heard of the platform container's
   filesystem.

So every path lmer derives inside the platform container is a promise about
the host, and a mount that renames it makes the platform lie in a way
nothing checks. Mount `~/.lmer` at `/home/developer/.lmer` while `HOME` is
/home/developer and the platform works fine right up until it spawns a
session — at which point the session's `-v` arguments name
`/home/developer/.lmer/...`, and:

- if the host has no such path, Podman **creates the directories**
  (root-owned under rootful, or empty under rootless). The session starts,
  sees an empty ask channel, an empty transcript directory and an empty
  session-log directory, and the platform reads its own — separate, still
  empty — copies. Nothing errors.
- if the path is a bare name rather than absolute, Podman reads
  it as a **named volume** and helpfully creates one. Same silence.
- if the host *does* have such a path (an actual `developer` user), the
  session's files land in a stranger's home.

None of the three is a crash, which is why this section is shouting. The
failure mode is a fleet of sessions whose logs, transcripts and ask
channels are written to one place and read from another.

### Three config fields that point outside the mount

`~/.lmer/platform/config.json` arrives intact on the state mount — including
three fields that persist an absolute **host** path and override a state-dir
default. A value under `~/.lmer` rides the mount and is fine. A value outside
it names a path this container does not have, and not one of the three says so:

- **`lmer_bin`** (`src/lmer_platform/config.py:211`) — the executable the
  daemon spawns per session. `spawn.resolve_lmer_bin`
  (`src/lmer_platform/spawn.py:564-581`) returns it verbatim, so a path into a
  host checkout (`/home/you/src/lmer/.venv/bin/lmer`) makes **every spawn fail
  with ENOENT**, surfacing from a drain thread rather than at the call site.
  Removed, `lmer` is found on the image's `PATH` — which is the copy this image
  was built with, and the one you want.
- **`secret_file`** (`config.py:208`, read by `secret_path`,
  `config.py:235-240`) — where the shared secret lives. An unmounted path is an
  empty path in here, so `ensure_secret` **mints a new secret** and every client
  holding the old one is refused. Nothing errors: minting one is exactly what a
  first run does.
- **`work_repo_mirror`** (`config.py:213`, read by `mirror_path`,
  `config.py:242-246`) — the mirror
  clone the fleet view is read from. An unmounted path is **re-cloned into the
  container's ephemeral filesystem** on every start: a full clone per restart,
  thrown away with the container, while the host's mirror sits untouched.

Two of them have environment equivalents that beat the file and have the same
problem — `LMER_PLATFORM_SECRET_FILE` and `LMER_PLATFORM_WORK_REPO_MIRROR`.

So for each of the three: either mount the path it names **path-identically**
(`--mount-rw` on `lmer platform --container`) or remove the field from `config.json` before
containerizing, and let the default under `~/.lmer` take over. The launcher checks
all three against the mounts it is actually making and prints a note naming the
field, the path and the predicted failure; it also declines to forward those two
variables when the path they name is not covered by a mount. Worth reading
those notes rather than skimming past them: the state dir most likely to carry
these fields is one that has already served a bare-host platform, which is the
state dir [the runbook](#prerequisites) asks you to reuse.

A fourth value has the same shape when it names a [local work
repo](LOCAL-WORK-REPO.md): `work_repo_url` in `config.json`, or
`LMER_WORK_REPO`, set to a host path instead of a URL. The platform owns that
repo: its git server, mirror and timesheet writer open it, and each launch
from in here checks it. Sessions get only the git socket, which is under
`~/.lmer`. The default, `~/.lmer/work.git`, rides the state mount. When
`LMER_WORK_REPO` in the launcher's environment names a local repo elsewhere,
`lmer platform --container` mounts it read-write at the same path. When
`config.json`'s `work_repo_url` names one, the launcher prints the same note as
for the three fields above.

### Why there is no state-dir environment variable

Adding `LMER_STATE_DIR` would not fix this; it would hide it. The path has
to be identical on both sides of the mount, so a variable would only give
the operator a second place to make them disagree. One bind mount at one
path, and `HOME` telling the truth, is the whole configuration.

## What to mount

| Host path | Container path | Mode | Why |
|-----------|----------------|------|-----|
| `$HOME/.lmer` | **same absolute path** | rw | Config, shared secret, work-repo mirror, session registry, session logs, ask channels, transcripts, container-home, clone cache, user harnesses. Also the source of every session mount the platform constructs — hence path-identical. |
| the Podman socket | **same absolute path** | rw | Starting session containers (so service-mode sessions launched from the platform also receive the real host socket path). See [the socket](#the-container-runtime-socket). |
| `$HOME/.claude`, `$HOME/.claude.json` | same paths | ro | Harness credentials for spawned sessions (below). |
| `$HOME/.codex`, `$HOME/.pi` | same paths | ro | Same, for the other built-in harnesses. |
| `$HOME/.gemini`, `$HOME/.config/antigravity`, `$HOME/.config/gcloud` | same paths | ro | Same, for `agy` (OAuth token, settings, onboarding state, shared plugins/MCP, and GCP ADC). |
| `$HOME/.ssh`, `$HOME/.gitconfig` | same paths | ro | The platform's own `git` (work-repo mirror over SSH) and the first-run seeding of `~/.lmer/container-home`. |
| `$SSH_AUTH_SOCK` | same path | rw | Only if you use agent forwarding — see the caveat below. |
| a [local work repo](LOCAL-WORK-REPO.md) outside `$HOME/.lmer` | same path | rw | Only when `LMER_WORK_REPO` names one; the default `~/.lmer/work.git` is already under the state mount. |

`HOME` is passed as the host's home (`-e HOME=…`), the container runs
`--user <uid>:<gid>` matching the `BUILD_UID`/`BUILD_GID` the `core` image was
built with, and networking is `--network=host`. `lmer platform --container`
sets all of this automatically, along with `LMER_INSTALL_MODE=installed` (set
both by `--env` and in `/opt/addons/platform/bin/entrypoint`).

The table is the *default* install. What a config file can add to it is
[three fields that point outside the mount](#three-config-fields-that-point-outside-the-mount)
— `lmer_bin`, `secret_file`, `work_repo_mirror` — each of which has to be
mounted path-identically or removed before this topology is honest.

The control UI's validator panels (`GET /api/workrepo/schema`) run
`lmer-schema validate` in-process in the daemon, against the work-repo mirror
already under the state mount. The run is read-only, and there is nothing new
to mount or configure.

Credentials for git, incidentally, do not have to be mounted at all: the daemon
loads `~/.lmer/.env` at startup (`_load_env_files`,
`src/lmer_platform/daemon.py:584-601`, via `apply_env_file_defaults` in
`src/lmer_cli/cli.py:257-279`), so `LMER_WORK_REPO`, `LMER_WORK_REPO_TOKEN` and
`GITLAB_TOKEN*` put there ride the state mount and need no `-e` at all. Exported in the invoking shell instead, `lmer platform --container` forwards
them **by name** — the value is copied by the runtime and never appears in an
argument list.

`LMER_HOST` is forwarded by name too. The "Sent by" line under every thread
post names the host the daemon runs on (docs/COMMS.md), and in here that is the
container's hostname: with `--network=host` usually the machine's own, but an
override exported in the invoking shell would be lost without the forward.
Putting it in `~/.lmer/.env` works as well.

### Credential paths outside `~/.lmer`

Most of what lmer reads is already under the state directory —
container-home (`~/.lmer/container-home`), the clone cache
(`~/.lmer/clone-cache`), user-harness definitions and their install cache
(`~/.lmer/harnesses`, `~/.lmer/harness-cache`), and everything the platform
itself owns (`~/.lmer/platform/...`). One bind mount covers all of it.

Container-home lands there rather than in `/Agents/global` because the platform
entrypoint and launcher set `LMER_INSTALL_MODE=installed`, so
`detect_install_mode()` returns `INSTALLED`, `repo_root_path()` returns `None`,
and the container-home base falls back to `~/.lmer/container-home`
(`src/lmer_cli/cli.py`). Without `LMER_INSTALL_MODE=installed`, `/Agents/global`
contains `pyproject.toml` and `repo_root_path()` would try to bind-mount
container-local `/Agents/global/*` paths on the host. `LMER_INSTALL_MODE` is
stripped from spawned session containers so agent sessions keep their own
detection.

Harness credentials signed in through the platform UI (**Settings → Accounts**, supporting `agy`, `claude`, and `codex`) are stored under `~/.lmer/harness-auth/<harness>/`, which already rides the read-write `$HOME/.lmer` state mount (no extra host mount required), and take precedence over legacy host home credential paths. Legacy host files outside `~/.lmer` still rely on `plan_credential_mounts`
(`src/lmer_cli/mounts.py`), which resolves `~/.lmer/harness-auth/<harness>/<host_path>` first and falls back to `Path.home() / cred.host_path`, **checking that it exists** before
mounting it, so a host file outside `~/.lmer` has to be visible *inside* the platform container
or the session is started without it:

| Path | Declared at |
|------|-------------|
| `~/.claude/.credentials.json` | `src/lmer_cli/harness.py:230` |
| `~/.claude.json` | `src/lmer_cli/harness.py:231` |
| `~/.codex/auth.json` | `src/lmer_cli/harness.py:261` |
| `~/.pi/agent/auth.json` | `src/lmer_cli/harness.py:297` |
| `~/.pi/agent/models.json` | `src/lmer_cli/harness.py:303` |
| `~/.gemini/antigravity-cli/{antigravity-oauth-token,settings.json,jetski_state.pbtxt,installation_id}` | `src/lmer_cli/harness.py` |
| `~/.gemini/config/{config.json,mcp_config.json}` | `src/lmer_cli/harness.py` |
| `~/.config/antigravity/{credential-user-scope,plugin-secrets.json}` | `src/lmer_cli/harness.py` |
| `~/.config/gcloud/application_default_credentials.json` | `src/lmer_cli/harness.py` |

The `.claude` mount covers one more read on the platform's own side: the
default transcript root it resolves a recorded pointer against is
`~/.claude/projects` (`transcripts.transcript_root`, overridable with
`LMER_PLATFORM_TRANSCRIPT_ROOT`). Read-only is right there too — a
session's transcripts are mounted in from `~/.lmer/platform/logs/`, so
nothing writes to that root.

Mounted read-only, and read-only is correct: the platform container only
*stats* these files. The session's own mount is `rw` where the harness
refreshes tokens (`CredentialMount.mode`), and that mount is created by the
host daemon from the host path — independent of how the platform container
sees it.

The *shape* of each mount is the containing directory where the credential has
one (`.claude/`, `.codex/`, `.pi/`, `.gemini/`, `.config/antigravity/`, `.config/gcloud/`, `.ssh/`) and the file itself where it does
not (`.claude.json`, `.gitconfig`). Directories are preferred because a
credential rewritten via temp-file-and-rename replaces the inode, which a file
bind mount pins to the old one — but the rename happens *inside* the mounted
directory, so mounting the directory sees each new inode as it appears. The two
file mounts are safe here for the reason above rather than by luck: nothing in
the platform container reads their contents, it only checks that they exist, and
the session's own mount is resolved by the host daemon from the host path. If
you find yourself wanting to *read* a mounted credential file in here, that
reasoning stops holding and the mount should become its directory.

More paths outside `~/.lmer` are opt-in and yours to add
(`--mount-ro` / `--mount-rw` on `lmer platform --container`, which mount path-identically):

- **User-installed harnesses** may declare any home-relative credential
  file in their manifest (`credential_mounts`), and the guard only requires
  a regular file resolving under the host home. If yours keeps credentials
  outside `~/.lmer`, mount that path too.
- **`LMER_TASKDEF_PATHS`**, **`LMER_PRESETS_FILE`**, `--mount-file` /
  `--mount-dir` and `LMER_MOUNT_FILES` / `LMER_MOUNT_DIRS` are all
  existence-validated in-process before becoming a session mount. Whatever
  they point at must be visible at the same path.
- **`LMER_CLONE_CACHE_DIR`**, if you moved the clone cache out of
  `~/.lmer`: mount it **rw**. The mirror maintenance runs as a fork of the
  spawning `lmer` — inside the platform container — and writes to it
  (`resolve_host_clone_cache_dir`, `src/lmer_cli/mounts.py:611-655`). The
  default under `~/.lmer` is already covered.
- **`~/.cache/uv`** (or `UV_CACHE_DIR` / `XDG_CACHE_HOME`), if you set
  `LMER_MOUNT_UV_CACHE`: it is existence-checked in-container
  (`resolve_host_uv_cache_dir`, `src/lmer_cli/mounts.py:565-587`), so
  without the mount the check silently declines and the session gets no
  cache. The helper handles this one when the variable is set.
- **Whatever `lmer_bin`, `secret_file` or `work_repo_mirror` names**, if your
  `config.json` sets them outside `~/.lmer` —
  [above](#three-config-fields-that-point-outside-the-mount) for what each one
  breaks when it is not mounted.

### Rough edges of `HOME` without the home directory

Only `~/.lmer` and the paths above are mounted, so the rest of `$HOME`
inside the platform container is whatever the runtime created to hold the
mount points — root-owned and unwritable by the container user. Nothing
lmer does needs to write elsewhere under `$HOME` today, but a tool that
decides to (`git` appending to `~/.ssh/known_hosts`, a CLI writing
`~/.config/...` outside the state dir) will fail with a permission error
rather than something legible. Worth knowing before you read one.

Reading it is fine, and something does: the detached clone-cache updater is
started with `cwd=Path.home()` (`src/lmer_cli/cli.py:1523`), deliberately —
"a trusted, always-present cwd". That holds here only because the runtime
created the directory to hold the `~/.lmer` mount point. It is the closest
thing to a canary for this section: if `$HOME` inside the container ever
turns out not to exist, that is the code that notices first.

The `$SSH_AUTH_SOCK` mount has a second caveat: the socket path belongs to
a login session on the host, so it goes stale when that session ends and
the mount then points at nothing. Fine for a spike, not something to bake
into a unit file.

## Networking

Run with **`--network=host`**. Three separate reasons, all of them about
loopback:

1. **Session control planes publish on host loopback.** Every session's
   control plane is published as `-p 127.0.0.1:<port>:<port>`
   (`_publish_host_ports`, `src/lmer_cli/cli.py:191-204`), and the platform
   dials `127.0.0.1:<port>` to type into a session
   (`_DEFAULT_CONTROL_HOST`, `src/lmer_platform/session_io.py:272`). In its
   own network namespace the platform would dial itself.
2. **Free ports are picked by binding.** The spawning `lmer` picks a
   session's control port by probing for a free one on `127.0.0.1` before
   the container starts. In a private namespace it would probe the wrong
   loopback and hand out ports the host has already published.
3. **The UI is reachable the way it is on a bare host.** In the host
   namespace, a loopback bind (the default, spec D14) is *host* loopback —
   so `http://127.0.0.1:8600` works from a browser on the host, and
   remote access is the same reverse-proxy question as ever.

With `--network=host` the image's `EXPOSE 8600` and any `-p` are moot: the
daemon's own bind address is the only thing that decides where it listens.
That stays an opt-in — `LMER_PLATFORM_BIND_ADDRESS` (or `bind_address` in
`config.json`) — and a non-loopback bind serves **plaintext**, which the
startup notice says out loud (`binding_notice`,
`src/lmer_platform/config.py:564`).

Weigh that opt-in against what this container holds: a read-write runtime
socket, which is [root-equivalent on the host](#the-container-runtime-socket).
Binding `0.0.0.0` here does not merely expose a control plane in plaintext — it
means anyone who can reach the port and present the shared secret (sent in
clear, over a network that can read it) can create containers on this host as
root. On a spike host behind nothing, prefer loopback plus an SSH tunnel.

### Sessions dialing back to the platform

One session type talks back to the API: the assistant, which is handed
`LMER_PLATFORM_URL` and the shared secret in its environment. That URL
comes from `container_base_url` (`src/lmer_platform/config.py`), which
answers "where can a container *this host starts* reach the platform" — and
a session container is a normal bridged container, **not** in the host's
network namespace. So host networking for the platform changes nothing
here: a loopback or wildcard bind resolves through Podman's
`host.containers.internal` alias; you can also bind a routable address or set
`LMER_PLATFORM_CONTAINER_URL` explicitly.

`LMER_PLATFORM_CONTAINER_URL` accepts a loopback URL, deliberately
(`_override_reach`): it is wrong for standard container networking, but it is
exactly what an operator whose sessions run in the host's network namespace
would correctly write, and second-guessing an explicit setting is how an
escape hatch stops being one. Which is to say: it is the right knob if you
make the *sessions* host-network too, and the wrong one otherwise.

## The container runtime socket

Mount the host's Podman socket **rw at the same absolute path as on the host**
(`--socket $SOCKET`, with `-e CONTAINER_HOST=unix://$SOCKET` and
`LMER_CONTAINER_RUNTIME=podman`) and pass `--group-add <socket gid>`.
`lmer platform --container` sets both automatically (matching the
path-identity invariant so platform-started `--service` sessions on rootless
Podman resolve `/run/user/<uid>/podman/podman.sock`); manual container runs
without `-e CONTAINER_HOST` fall back to the `core` image's default
`CONTAINER_HOST=unix:///run/podman/podman.sock`.
The `service` addon overlay provides `podman-remote` (symlinked at
`/opt/addons/service/bin/podman` and added to `PATH` by
`/opt/addons/platform/bin/entrypoint`) so spawned sessions get native Podman
flags (`--userns=keep-id`, etc.) against either a rootless or rootful host Podman
socket.

Say the size of that grant plainly: **read-write access to the runtime socket is
root-equivalent on the host (for rootful sockets, or full user privilege for rootless sockets).**
Anything that can talk to it can start a container binding host paths or
devices. That is inherent to a platform whose job is starting containers — it is
the same grant the bare-host install has, where the invoking user can invoke
`podman` directly — but in a container it is easy to read the isolation as a
boundary, and it is not one. `--security-opt no-new-privileges` in the launcher
is hygiene inside the container and nothing more (and the `core` image omits
`sudo` and `gh`/`glab`/`uv`). So: who can reach the API,
and over what, is a question about host access. See
[the bind address](#networking) for the one setting that widens it.

SELinux is handled uniformly:
`lmer_cli.runtime._is_selinux_enforcing()` reads `/sys/fs/selinux/enforce`
rather than shelling out to `getenforce`, which this image does not carry
(`selinux-utils` is not installed). The kernel exposes selinuxfs inside the
container on an enforcing host, so the sessions this daemon spawns get
`--security-opt label=disable` and the `,z` relabel suffix on their bind
mounts there just as a bare-host install would — an enforcing host would
otherwise fail every spawned session on AVC denials against `/workspace`
while the platform container itself ran fine.

## Upgrading

```bash
lmer build --variant core --addon platform --addon service   # or pull from registry
podman stop lmer-platform && podman rm lmer-platform
lmer platform --container
```

State lives entirely in the mounted `~/.lmer`, so the container is
disposable and no migration step exists. Both the `core` runtime image and the
`platform` UI addon are pinned to the same `lmer` version/commit tag in registry
mode (and rebuild automatically on source/`web/` input changes in local checkout
mode) so the UI bundle never drifts from the API it talks to. The session image
(`base` / `dev` / `browser`) is a separate upgrade: the spawning `lmer` resolves
its tag from *its own* environment/install unless `LMER_IMAGE` says otherwise, so
a `core` container from a newer commit will pull or look for the matching session
image tag unless you pin `LMER_IMAGE`.

To run what is about to be released, see
[Running next-release](#running-next-release).

### Running next-release

`lmer platform --container --release-channel next-release` runs the newest
build of the next-release branch instead of the build matching the host
`lmer`'s own version. `LMER_RELEASE_CHANNEL=next-release`, exported or in
`~/.lmer/.env`, does the same; the flag wins over it, and `release` (the
default) is the behaviour described above, unchanged.

Every push to the next-release branch moves the `next-release-core` tag
([CI.md](CI.md#the-next-release-tag)). On each launch the launcher pulls it,
reads which commit it was built from (the image's `io.lmer.local-version`
label, `g<sha7>`), and pins everything else to that commit:

| Piece | Runs as | Pulled from |
|-------|---------|-------------|
| core | `lmer:<sha7>-core` | `${LMER_REGISTRY}:next-release-core` |
| `platform` addon | `lmer-addon-platform:<sha7>` | `${LMER_REGISTRY}/addons/platform:<sha7>` |
| `service` addon | `lmer-addon-service:latest` | GHCR (`ghcr.io/lmer2/lmer-addon-service`), whatever `LMER_REGISTRY` says |
| sessions | `lmer:<sha7>` | `${LMER_REGISTRY}:<sha7>`, resolved by the `lmer` inside core, which reports `<release>+g<sha7>` |

So the API, the UI and the sessions are always one commit, and a launch after a
newer push moves all three together. The `<sha7>` tags never move, so cached
copies stay correct. If the pull fails (offline, say), the cached
`next-release-core` runs, with a note saying so. The launcher passes the
registry it used into the container as `LMER_REGISTRY=<value>`, so the
sessions look in the same place even when the value came from a `.env` file.

Because the `<sha7>` tags never move, nothing replaces them either: each newer
next-release you launch leaves its `lmer:<sha7>-core`,
`lmer-addon-platform:<sha7>` and `lmer:<sha7>` images on the host, and lmer
removes none of them. On a long-lived next-release host, list them with
`podman images 'lmer*'` and `podman rmi` the sha tags other than the current
one.

Two settings still override the pins. `LMER_ADDON_REGISTRY`, when set, is the
source of every addon, `service` included, which the GitLab registry does not
publish: leave it unset on this channel. `LMER_IMAGE`, when set, is forwarded
and names the session image instead of `lmer:<sha7>`; the launcher notes it,
and sessions stay on the pinned commit only once it is unset.

What it needs:

- **`LMER_REGISTRY` set to the project's GitLab container registry** (the
  repository CI calls `${CI_REGISTRY_IMAGE}`), the only registry that carries
  next-release images. Unset, or left at the GHCR default, the launcher refuses
  with exit 2 before pulling anything. Log in to it once with
  `podman login <registry host>`.
- **A host `lmer` that has `--release-channel`.** Until it is in a release,
  only the next-release branch has it, so install the host `lmer` from there:

  ```bash
  uv tool install --force "lmer @ git+https://<gitlab-host>/<project-path>.git@prep-release"
  ```

  The project is private and uv clones through git, so the clone needs
  credentials: on a host with no git credential helper this fails (or
  prompts). Either set up a credential helper or a token with
  `read_repository` for `<gitlab-host>`, or install over SSH with a key the
  project accepts:

  ```bash
  uv tool install --force "lmer @ git+ssh://git@<gitlab-host>/<project-path>.git@prep-release"
  ```

  The host `lmer` only launches the container: the platform and its sessions
  run the next-release build, whichever commit the host `lmer` came from.

`--local` is refused on this channel, since it builds from a checkout instead
of pulling. `--image <ref>` replaces the core image: it is pulled only when
missing and runs as given, and the addon is pinned to that image's label.
`--print` pulls nothing: it pins from the local copy of `next-release-core`
and fails, saying how to pull it, when there is none. `--no-build` uses the
cached copy without refreshing it.

To switch a running platform to next-release:

```bash
podman rm -f lmer-platform
export LMER_REGISTRY=<the project's GitLab registry>   # or set it in ~/.lmer/.env
lmer platform --container --release-channel next-release
```

To go back to the release, remove the container again, unset
`LMER_REGISTRY` (or remove it from `~/.lmer/.env`) so release images come from
GHCR again, and start it without `--release-channel`.

Known gap: sessions on a next-release host also need their harness addons
(`claude`, `node`, …). The spawning `lmer` pulls those from
`${LMER_REGISTRY}-addon-<name>`, which the GitLab registry does not publish,
so a session starts only when the addon is already on the host under its local
name. Seed one from GHCR with, for example,
`podman pull ghcr.io/lmer2/lmer-addon-claude:latest` followed by
`podman tag ghcr.io/lmer2/lmer-addon-claude:latest lmer-addon-claude:latest`.
An addon already on the host stops refreshing on this channel: once it is a
day old (under the default `LMER_ADDON_PULL=daily`), each spawn tries
`${LMER_REGISTRY}-addon-<name>:latest`, fails, warns
"Could not refresh addon" and starts on the cached copy, so the harness CLIs
stay at that version for as long as the host is on next-release. The same
pull-and-tag from GHCR refreshes one.

The upgrade to a daemon that keys schema-2 runs by uid (`host/project/<uid>`)
re-keys tracked runs in place, without an operator step. Its first state
build — and every `POST /api/rescan` — looks at each tracked entry that still
has a slug key while its slug group holds schema-2 records, and never reads
such an entry as "the group's newest record":

- **Bound** when one record is provably that run's: the group holds exactly
  one record, it is schema-2 and the registry entry of the run's last session
  does not contradict it, or exactly one record's launcher matches that
  registry entry. The entry is re-keyed to
  `host/project/<uid>`, its meta, relations, check-in marks, references and
  project home move with it, and the old key stays as an alias in `runs.json`
  so a stale reference still resolves — to the bound record, never to the
  group's newest.
- **Unresolved** otherwise: the fleet row says **re-adopt by uid** and lists
  the candidate records (uid, start time, name), and resume and answer on it
  are refused (`run_unresolved`) with that list. `POST /api/runs/adopt
  {host, project, uid}` — or `lmer-ctl runs adopt <host>/<project>/<uid>` —
  binds it to the chosen record. An adopt by uid first runs the same
  examination on the entry it would bind, so an entry no state build has
  looked at yet (`lmer platform adopt` never builds state) is bound only on
  the launcher proof above: if that binds it to another record, the uid you
  named becomes a row of its own beside it. A body `slug` naming an entry
  that does not list the record as a candidate is refused (400) and nothing
  moves, and adopting by uid is refused on a schema-1 work repo, which has no
  execution records.

A carry that meets a different value already under the new key keeps both and
the row says `re-adopt by uid: conflicting <store> state` (`index` when the two
entries' notes differ). Timestamps and revisions never conflict: an origin
stamp (`first_seen`, `created`, `created_at`) keeps the earlier value, every
other stamp and a revision the later one. To clear the mark, write the conflicting field (set the title, or adopt
with a `note`), which replaces the kept pair, then re-adopt by uid: the mark
goes for every store that no longer holds two values. Entries whose group
holds no schema-2 record — every schema-1 run — keep their slug key unchanged.

### Restart semantics, and what breaks today

On a bare host, sessions survive a daemon restart. Each session's container
is detached and labelled, so the daemon's death costs it nothing; the new
daemon finds it by label and follows it again — see
[CONTAINER-LIFECYCLE.md](./CONTAINER-LIFECYCLE.md) (spec R11, T36).

In this topology the `lmer` followers live **inside the platform
container**, in its PID namespace. So every platform upgrade — every
`podman restart`, every stop/run — kills all of them. Two consequences,
one benign and one not:

- **Scrollback survives.** The canonical session log is written by the
  supervisor *inside the session container*
  (`lmer_cli.supervisor.SessionLog`) into a directory mounted from
  `~/.lmer/platform/logs/<id>.session/`, and the read path prefers it when
  it holds anything (`session_io.canonical_log`). The host-side tee dying
  costs nothing for a session whose image writes its own log.
- **Re-attach does not, yet, for sessions started before #444.** Sessions
  launched since are found by container label rather than by pid, which
  sidesteps the namespace problem below
  ([CONTAINER-LIFECYCLE.md](./CONTAINER-LIFECYCLE.md)); that path has not
  been verified in this topology yet. For the older sessions: `reattach_all`
  (`src/lmer_platform/reattach.py:814`) is scoped to
  `registry.list_sessions(live_only=True)`, and liveness is
  `kill(pid, 0)` plus a `/proc` zombie check against the pid recorded in
  the registry entry (`registry.is_live`,
  `src/lmer_platform/registry.py:138-205`). Those pids were minted in the
  *previous* container's PID namespace. In the new namespace they are
  almost all absent — so the whole fleet is skipped, quietly, and
  `control_endpoint` refuses input for each session before it even reads
  the port (`src/lmer_platform/session_io.py:708`). Worse and less likely:
  a recycled pid number matches something unrelated in the new namespace
  and a dead session reads as live.

**So today, after restarting the platform container, expect every session
to become read-only.** The containers are still running and their logs
still grow; the platform just will not type into them. Confirming that
prediction is step 5 of the runbook.

The fix is pass 2, deliberately after the spike rather than before it:
stamp registry entries with an epoch identifying the platform incarnation
that wrote them, and for entries from a foreign epoch prefer the session's
own `/healthz` probe over the pid check — the session control plane answers
it for as long as it is up, and it is namespace-independent. Nothing in
this doc should be read as claiming that already works.

What does work since #538: an entry re-attach marked `detached` is treated
as one inherited from a previous daemon, whatever its pid says. `POST
/api/prune` removes such an entry when a plain TCP connect to its recorded
control port is refused. It is not an HTTP call, so a configured proxy
cannot answer for the port. A timeout, any other socket error, or a missing
port or token keeps the entry. The assistant lookup lets a detached
assistant win only when it is the recorded one or nothing else is live.
`platform_multiple_assistants` is logged once per change of the competing
set or of the incumbent, not on every poll.

## Spike runbook

The point of the walk is to confirm or refute seven predictions with
observations, not to demonstrate that it works. **Record raw output per
item** — the log lines, the JSON, the arguments — rather than a verdict;
a "worked" with no paste is not usable by whoever implements pass 2.

### Prerequisites

- Podman reachable by the invoking user (rootless or rootful socket active),
  and the session image present on the host or pullable.
- A working bare-host platform state directory at `~/.lmer` — ideally one
  that has already served sessions, so the registry is not empty.
- `BUILD_UID`/`BUILD_GID` for the build equal to the uid/gid that owns
  `~/.lmer`.
- The work-repo URL configured (`work_repo_url` in
  `~/.lmer/platform/config.json`, or `LMER_WORK_REPO`), or the fleet view
  comes back empty and reads as a bug.
- **No bare-host `lmer platform run` at the same time.** One state
  directory, two daemons, one registry — do not.

### Walk

1. **Build** (optional; `lmer platform --container` auto-builds or pulls):
   `lmer build --variant core --addon platform --addon service`.
2. **Inspect the command** first: `lmer platform --container --print`. Check by
   eye that `$HOME/.lmer` appears on **both** sides of its `--volume`, that
   `HOME` is your host home, that `--user` matches `id -u`/`id -g`, and that
   both `--mount type=image,...,destination=/opt/addons/service` and
   `destination=/opt/addons/platform` are present. Keep the notes it writes to
   stderr — an unmounted `config.json` path is named there, and that is checklist item (g).
3. **Start it**, then `podman logs -f lmer-platform`. Expect the bind
   notice (`🛰  Platform listening on …`), the secret hint, possibly the
   mirror notice — and **no** "Control UI not built" line. Then open the UI,
   or reach the API:

   ```bash
   SECRET="$(podman exec lmer-platform lmer platform secret)"
   curl -sS -u ":$SECRET" http://127.0.0.1:8600/api/health
   ```

4. **Spawn a session** from the UI (or `POST /api/sessions`), and use it:
   the terminal view must stream, and typed input must land. Note the
   session id.
5. **Restart** — `podman restart lmer-platform` — and watch the logs
   through startup. Then re-open the same session.
6. **Work the checklist** below against what you just saw.

### Checklist

Each item names the prediction, where to look, and what to record.

**(a) The fleet is skipped on re-attach (expected to FAIL today).**
Prediction: after step 5, no session re-attaches; the terminal still shows
growing scrollback but input is refused.
Where: the daemon log at startup — absence of the `🔌 N session(s)
survived the last daemon` notice (`reattach.startup_notice`) is the signal,
and `platform_reattach_failed` lines if anything raised instead. Then
`POST /api/sessions/<id>/input` and record the status and message (expect
`session … is not running (its process is gone)`). Compare the `pid` in
`~/.lmer/platform/sessions/<id>.json` against `podman exec lmer-platform
ps -ef` **and** the host's own `ps -ef` — record all three. If a recorded
pid *does* match a live process in the new container, say so loudly: that
is the collision case, and it is worse than the skip.

**(b) A path outside `~/.lmer` is read and not mounted.**
Prediction: the mount set in this doc is complete for a default install.
Where: `podman inspect` the session container the platform started and dump
its `Mounts` — every `Source` must be a host path that exists **with
content**. Then `podman exec lmer-platform ls -la "$HOME"`: any root-owned
directory in there that is not one of the mount points is a path the
runtime invented for a mount, and each one is a gap in this doc's table.
Look for the same on the host, under `~` and wherever a spawn touched.
Record the whole listing.

**(c) Credential mounts reach the spawned session.**
Prediction: the session authenticates exactly as a bare-host session does.
Where: the spawn's own output/log (`~/.lmer/platform/logs/<id>.log`) — the
`🔑` announce lines and any `⚠️  User harness …` skip warnings — plus the
`Mounts` from (b) filtered to the credential paths. Then confirm from
inside the session that the harness is authenticated. If a credential path
is missing from the mount list, record which harness declared it.

**(d) The UI is served from the overlay bundle.**
Prediction: `/opt/addons/platform/ui`, not a state-dir copy, not "unbuilt".
Where: `podman exec lmer-platform lmer platform status` and checking inside the container: `podman exec lmer-platform sh -c 'cat /Agents/global/BUILD_INFO; ls /opt/addons/platform/ui'`,
and the absence of the "🖼  Control UI not built" startup line. Cross-check the commit in
`BUILD_INFO` against what you built. If `~/.lmer/platform/ui` also exists
from an earlier bare-host `setup-ui`, note it: `/opt/addons/platform/bin/entrypoint`
sets `LMER_PLATFORM_UI_DIST=/opt/addons/platform/ui`, which wins over the state
dir (`ui_build.dist_dir` prefers the variable), and this is the case that proves it.

**(e) A session that dials back reaches the platform.**
Prediction: with Podman's `host.containers.internal` (`source=host-alias`),
a loopback or wildcard bind resolves automatically; behind a proxy or custom
network `LMER_PLATFORM_CONTAINER_URL` overrides it.
Where: start the assistant (`POST /api/assistant/start`) and read
`~/.lmer/platform/assistant.env` for `LMER_PLATFORM_URL` /
`LMER_PLATFORM_UNREACHABLE`, and confirm the assistant's requests arrive. If
you override with `LMER_PLATFORM_CONTAINER_URL`, record the value and that the
loopback shape was accepted.

**(f) The clone-cache updater writes to the mounted cache.**
Prediction: mirror maintenance forked by the in-container `lmer` lands in
the host's cache, not in the platform container's filesystem.
Where: `ls -la ~/.lmer/clone-cache/` on the **host** before and after a
spawn (timestamps, new mirror directories) and
`~/.lmer/logs/clone-cache.log`. Record ownership of anything new — a
root-owned entry means the path was created by the runtime for a mount and
not by the updater. If you moved the cache with `LMER_CLONE_CACHE_DIR`,
record whether you mounted it `rw` and what happened either way.

**(g) `config.json`'s host-path fields are covered by the mounts.**
Prediction: a state dir that has served a bare-host platform may set
`lmer_bin`, `secret_file` or `work_repo_mirror` to a host path outside
`~/.lmer`, and each one then fails as
[described above](#three-config-fields-that-point-outside-the-mount) — ENOENT
on every spawn, a newly minted secret, a mirror re-cloned into the container.
Where: read `~/.lmer/platform/config.json` and record those three fields
verbatim (absent, or `null`, is the answer you want). Record the launcher's
notes about them from step 2, including whether it declined to forward
`LMER_PLATFORM_SECRET_FILE` / `LMER_PLATFORM_WORK_REPO_MIRROR`. If a field is
set: `podman exec lmer-platform ls -la <path>` — missing or empty is the
prediction — and then compare `podman exec lmer-platform lmer platform secret`
against the host's `cat ~/.lmer/platform/secret`. Two different values is the
re-minted case, and it is the explanation for any client that suddenly gets a
401.

Anything the walk turns up that is not on this list is the most valuable
part of it. Write it down verbatim.

## Non-goals

- **Session containers are unchanged.** Nothing here alters how a session
  is built, mounted or run. The platform in a container starts the same
  sessions the bare-host platform does, beside itself, through the host's
  Podman service. No nesting.
- **The bare-host install stays supported.** `uv tool install` +
  `lmer platform setup-ui` + `lmer platform run` remains the reference
  deployment, and `setup-ui` is not deprecated by the baked bundle.
- **No TLS, no reverse proxy, no orchestration.** The daemon terminates no
  TLS (spec D9) in a container any more than on a host, and
  `lmer platform --container` is a launcher rather than a supervisor unit (use
  systemd/Quadlet if you want host boot supervision).
- **No new state-dir indirection.** See
  [why there is no state-dir environment variable](#why-there-is-no-state-dir-environment-variable).

## See also

- [SERVICE-MODE.md](./SERVICE-MODE.md) — the socket-mount and `--group-add`
  convention this image reuses, and the Podman socket table.
- [CONTAINER.md](./CONTAINER.md) — runtime detection, SELinux, build-time
  uid/gid handling for the session image.
- [LMER-CLI.md](./LMER-CLI.md) — the environment variables the spawned
  `lmer` reads (`LMER_IMAGE`, `LMER_CLONE_CACHE_DIR`, `LMER_MOUNT_*`,
  `LMER_TASKDEF_PATHS`).
