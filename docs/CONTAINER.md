# Container Runtime Support

This project provides a FIPS 140-2 compliant development environment using Oracle Linux 9, running on Podman.

## Table of Contents

- [Quick Start](#quick-start)
- [Container Runtime Selection](#container-runtime-selection)
  - [Implementation](#implementation)
- [FIPS Compliance](#fips-compliance)
  - [Why Oracle Linux 9 / FIPS?](#why-oracle-linux-9--fips)
  - [What is FIPS 140-2?](#what-is-fips-140-2)
  - [Container Features](#container-features)
  - [Verification](#verification)
- [Podman Behavior and Configuration](#podman-behavior-and-configuration)
  - [Build Commands](#build-commands)
    - [User Namespace](#user-namespace)
  - [Socket Location](#socket-location)
  - [SELinux Support](#selinux-support)
- [Container Usage](#container-usage)
  - [Development Workflow](#development-workflow)
  - [Status Line](#status-line)
  - [Volume Mounts](#volume-mounts)
  - [User ID and Permissions](#user-id-and-permissions)
    - [Build-Time User ID Handling](#build-time-user-id-handling)
    - [Runtime User ID Handling](#runtime-user-id-handling)
    - [Custom User IDs](#custom-user-ids)
  - [Security Settings](#security-settings)
- [Makefile Commands](#makefile-commands)
- [Environment Variables](#environment-variables)
  - [How the environment reaches the container](#how-the-environment-reaches-the-container)
- [Building for Production](#building-for-production)
- [Troubleshooting](#troubleshooting)
  - [FIPS Mode Not Enabled](#fips-mode-not-enabled)
  - [Cryptography Errors](#cryptography-errors)
  - [Permission Issues](#permission-issues)
  - [Podman Socket Issues](#podman-socket-issues)
  - [SELinux Issues (Podman)](#selinux-issues-podman)
  - [Runtime Detection Issues](#runtime-detection-issues)
- [Performance Considerations](#performance-considerations)
- [Security Benefits](#security-benefits)
  - [Podman Advantages](#podman-advantages)
- [Integration with CI/CD](#integration-with-cicd)
- [Container Image Details](#container-image-details)
- [Notes](#notes)

## Quick Start

```bash
# Build the container image
make build

# Run lmer with Claude in a fresh container (lmer needs a task)
make lmer ARGS="chat https://github.com/org/repo"

# Run tests locally
make test

# See all available commands
make help
```

## Container Runtime Selection

LMER uses **Podman** exclusively:

1. **`LMER_CONTAINER_RUNTIME` set**: Must be `podman` (trimmed and case-insensitive); any other value (including `docker`) or a missing `podman` binary on `PATH` raises an error
2. **Podman found**: Uses `podman`
3. **Not found**: Shows an error message asking you to install Podman

If you have an older `~/.lmer/.env` or shell profile that sets `LMER_CONTAINER_RUNTIME=docker`, remove it or change it to `podman`. Host runtime selection does not propagate into session containers (`LMER_CONTAINER_RUNTIME` is stripped from container env), while the platform container sets `LMER_CONTAINER_RUNTIME=podman` and `CONTAINER_HOST` for `podman-remote` (from the `service` addon): `lmer platform --container` mounts the host's Podman socket at its host path and sets `CONTAINER_HOST=unix://<that path>` (on a rootless host, `/run/user/<uid>/podman/podman.sock`); the image's `CONTAINER_HOST=unix:///run/podman/podman.sock` is only the fallback for a hand-run container.

### Implementation

All entrypoints require `podman` and honor `LMER_CONTAINER_RUNTIME` under the same rule (`podman` only):

- **Makefile**: Uses `podman` (override via `RUNTIME=podman`). Invalid `LMER_CONTAINER_RUNTIME` values fail runtime targets (`build`, `build-nocache`, `fips-check`, `info`, and `security-scan`)
- **Python (`src/lmer_cli/runtime.py`, `src/lmer_platform/container_run.py`)**: `detect_runtime()` and `lmer platform --container` check `shutil.which("podman")` and reject non-`podman` `LMER_CONTAINER_RUNTIME`
- **Shell scripts** (`bin/lmer-reset`): Require `podman` on `PATH` and reject non-`podman` overrides

## FIPS Compliance

### Why Oracle Linux 9 / FIPS?

The container is built on `oraclelinux:9-slim-fips`. This base satisfies a FIPS 140-2 compliance requirement: cryptographic operations (TLS, hashing for signed commits, etc.) inside the container must run against a validated module. Oracle Linux 9 ships a validated OpenSSL and exposes `/proc/sys/crypto/fips_enabled`, which `make fips-check` verifies.

If you do not need FIPS, the image still works fine — it just trades a smaller base layer for a validated one. Slimmer Debian/Alpine-based images are not currently supported out of the box; the Containerfile is the single source of truth and contributions for an opt-in alternative base are welcome.

### What is FIPS 140-2?

Federal Information Processing Standard (FIPS) 140-2 is a U.S. government standard that defines minimum security requirements for cryptographic modules. When enabled:

- Only FIPS-approved cryptographic algorithms are available
- Non-approved algorithms (MD5, RC4, etc.) are disabled
- Cryptographic operations are validated

### Container Features

1. **Oracle Linux 9** - Enterprise-grade Linux with FIPS support
2. **FIPS Mode Enabled** - Cryptographic operations restricted to approved algorithms
3. **Python 3.14** - With FIPS-compliant OpenSSL bindings
4. **Security Hardening** - Runs as non-root user with minimal capabilities
5. **Resource Limits** - CPU, memory, and process limits to prevent fork bombs

### Verification

The container automatically verifies FIPS mode on startup:

```bash
# Check FIPS kernel mode
cat /proc/sys/crypto/fips_enabled  # Should output: 1

# Check OpenSSL FIPS
openssl version -a | grep -i fips

# Test Python crypto (inside container)
python3 -c "
import hashlib
# This works (FIPS-approved)
hashlib.sha256(b'test').hexdigest()
# This fails in strict FIPS mode
hashlib.md5(b'test').hexdigest()
"
```

## Podman Behavior and Configuration

### Build Commands

- Handles layer caching automatically (`podman build -t <image> -f Containerfile .`)

### User Namespace

- Adds `--userns=keep-id` when the container user is non-root — the default `developer` case (in `src/lmer_cli/runtime.py`)
- Maintains user ID mapping in rootless mode
- Preserves file permissions and SSH agent access
- A root container user (`--root-userns`, or an explicit `--user 0:0`) skips `--userns=keep-id`: under the default rootless map container root already IS the invoking host uid, and skipping the remap avoids podman's whole-rootfs chown on a cold image (issue #351)
- That chown is pre-warmed after every build or pull — one throwaway keep-id container, so the minutes are spent in `lmer build` rather than in the first session start (`LMER_NO_PREWARM=1` opts out). Warmed images are recorded in `~/.lmer/remapped/<image-id>`, which is what lets a spawn tell a cold image from a warm one when a different process did the building (issue #384)
- `--root-userns` (env: `LMER_ROOT_USERNS`) is the supported opt-in for that fast path; it requires rootless podman and is refused against a root-run podman engine. See `docs/LMER-CLI.md` for the security trade

### Socket Location

- Rootless: `/run/user/<uid>/podman/podman.sock`
- Rootful: `/run/podman/podman.sock`

### SELinux Support

- Uses `:Z` or `,z` suffix on volume mounts for SELinux private labeling
- Required on SELinux-enabled systems (RHEL, Fedora, etc.)
- Implemented in `src/lmer_cli/mounts.py` via `selinux_opt()` function

## Container Usage

### Development Workflow

1. **Build the image**
   ```bash
   make build
   ```

2. **Run lmer (Claude inside a fresh container)**
   ```bash
   make lmer ARGS="chat https://github.com/org/repo"
   # or directly:
   ./lmer chat https://github.com/org/repo
   ```

3. **Get an interactive shell in a fresh container**
   ```bash
   make lmer-shell
   # or directly:
   ./lmer --no-clone --exec bash
   ```

4. **Use rule enforcement (inside the container)**
   ```bash
   rgr          # Read global rules
   rgrpc        # Run commit gate
   pc           # Commit with verification
   ```

5. **Run tests**
   ```bash
   make test       # Quick tests locally
   make test-all   # All tests locally
   make fips-check # Verify FIPS mode in the container
   ```

### Status Line

Every Claude Code session in an lmer container gets a status line automatically — no user setup. The provisioned `settings.json` points `statusLine` at `claude-status` (on `PATH` via `/Agents/global/bin`), which delegates to the stdlib-only renderer `hooks/statusline.py`. It reads Claude Code's JSON status payload from stdin and prints one line of the form `group/project @ feature/x | develop | ctx 42%`: the repo (`LMER_REPO_PROJECT`, falling back to the git toplevel's basename), the current branch (`git branch --show-current` at the session's cwd, short timeout), the lmer task (`LMER_TASK`), and the percentage of the context window used (from the payload's `context_window` fields). Which segments render — and in what order — is configurable via `LMER_STATUSLINE` (issue #121), a comma-separated segment list; beyond the four defaults it offers `model`, `cost`, `5h`/`7d` (subscription usage-limit windows), `effort`, `duration`, and `lines` — see the `LMER_STATUSLINE` entry in [LMER-CLI.md](./LMER-CLI.md#lmer-specific-environment-variables). Segments whose inputs are unavailable are simply omitted — the payload schema evolves and the renderer degrades instead of erroring — and the 📦 (container) / ⚡ (danger zone) indicators are appended. No network or expensive calls are made on render. On every render the same numbers are also published as a small JSON document into `$LMER_STATUS_DIR` when the platform mounted one for the session, which is how the fleet view's status strip gets them (issue #248) — see [SESSION-STATUS.md](./SESSION-STATUS.md) for the format and [LMER-CLI.md](./LMER-CLI.md#lmer-specific-environment-variables) for the variable.

### Python Virtual Environments

The entrypoint activates the image's own venv at `/Agents/global/.venv`, then the project's `/workspace/.venv` (or `/workspace/venv`) if the workspace has one. `~/.bashrc` activates the project venv again in every later shell, including the `bash -lc` that runs an `--exec` command. Both go through `Ctl/container/venv-guard.sh` (baked into the image as `/home/developer/venv-guard.sh`), which skips a venv unless its own `bin/python3` runs and the path recorded in its `bin/activate` (`VIRTUAL_ENV='…'`, written by both `python -m venv` and `uv venv`) is the venv's own location. A venv built on the host and bind-mounted in usually fails one of those checks, because it records host paths that do not exist in the container. The entrypoint prints the reason once (`⚠️  Ignoring <venv>: its interpreter does not run in this container`, or `⚠️  Ignoring <venv>: it was built at <path>, not here`), and `~/.bashrc` skips the same venv silently. A venv that records no literal path, such as one made with `uv venv --relocatable`, is judged by its interpreter alone. Rebuild a skipped venv inside the container (for example `uv sync`) if the project needs it. Changes to the guard reach sessions after `lmer build`.

### Volume Mounts

- **Project Files**: `/home/developer/Agents/global` (live editing)
- **Workspace**: `/workspace` (current working directory)
- **Temporary Directory**: `/tmp` mounted as RAM-backed `tmpfs` by default when a container `--memory` cap is active (`rw,exec,nosuid,nodev,mode=1777`, size capped at 50% of container `--memory`; configured via `LMER_TMPFS_TMP` / `LMER_TMPFS_TMP_SIZE`, skipped automatically when `--memory` is dropped, e.g. missing cgroup v2 `memory` delegation, unless explicitly opted in via `LMER_TMPFS_TMP=1` / `LMER_TMPFS_TMP_SIZE`, or when `/tmp` is claimed by `--mount-dir`/`--mount-file`). Keeps `pytest` / build scratch files off disk while counting written pages against the container's `--memory` cgroup limit (or un-capped against host RAM/user slice if explicitly enabled without `--memory`).
- **Python venv**: Persisted in named volume `claude_venv`
- **Git Config**: Persisted in named volume `claude_git`
- **Claude Tracking**: Persisted in named volume `claude_tracking`
- **Global Rules**: `/Agents/global` (read-only safety rules)

### User ID and Permissions

The container is designed to match your host user ID to avoid permission issues when mounting volumes.

#### Build-Time User ID Handling

**Makefile Behavior**:
- Automatically detects your current user ID and group ID
- Passes them as build arguments: `BUILD_UID` and `BUILD_GID`
- Defaults to `$(id -u)` and `$(id -g)` if not explicitly set

**Containerfile Behavior**:
- Accepts `BUILD_UID` and `BUILD_GID` as build arguments
- Creates the `developer` user with matching IDs if provided:
  ```dockerfile
  RUN if [ -n "$BUILD_UID" ] && [ -n "$BUILD_GID" ]; then \
      groupadd -g "$BUILD_GID" developer && \
      useradd -m -s /bin/bash -u "$BUILD_UID" -g "$BUILD_GID" developer; \
  else \
      useradd -m -s /bin/bash developer; \
  fi
  ```
- Falls back to system-assigned UID/GID if build args are not provided

#### Runtime User ID Handling

- Uses `--userns=keep-id` for non-root container users — the default (in `src/lmer_cli/runtime.py`)
- Automatically maps your host UID/GID to the container user
- Works seamlessly even if container user has different IDs
- Preserves bind-mounted permissions and SSH agent access out of the box
- With a root container user (`--root-userns` opt-in) there is no keep-id remap at all: container root maps to your host uid under the default rootless namespace, so bind-mounted files land with the same host-side ownership

#### Custom User IDs

To build with specific user IDs:

```bash
# Override user IDs during build
BUILD_UID=1000 BUILD_GID=1000 make build

# Or export them first
export BUILD_UID=1000
export BUILD_GID=1000
make build
```

**Use Cases**:
- Building on a system where your UID differs from the target system
- CI/CD environments with specific user requirements
- Multi-user systems where you need consistent IDs

### Security Settings

The container runs with:
- Non-root user (`developer`)
- Dropped capabilities (only essential ones retained: CHOWN, DAC_OVERRIDE, FOWNER, SETGID, SETUID)
- No new privileges flag (`--security-opt no-new-privileges`)
- Resource limits when running via the `lmer` CLI (defaults; each overridable, see [LMER-CLI.md](./LMER-CLI.md)):
  - CPU: 1 core (`LMER_CPUS`, or per taskdef/repo: `LMER_<TASK>_CPUS`, `LMER_<TASK>__<REPO>__CPUS`; `--cpus` overrides all three)
  - Memory: 2GB (`LMER_MEMORY`, or per taskdef/repo: `LMER_<TASK>_MEMORY`, `LMER_<TASK>__<REPO>__MEMORY`; `--memory` overrides all three)
  - Process limit: 512 (`LMER_PIDS_LIMIT`, global only)
  - GPU: off by default (`LMER_GPU`, or per taskdef/repo: `LMER_<TASK>_GPU`, `LMER_<TASK>__<REPO>__GPU`; requires NVIDIA runtime support)

## Makefile Commands

```bash
# Core operations
make build          # Build container image
make build-nocache  # Build container image without cache
make rebuild        # Full rebuild from scratch (no cache)

# Run lmer
make lmer ARGS="<task> <target>"  # Run lmer with Claude in a fresh container
make lmer-shell     # Get a shell in a fresh lmer container

# Testing (local)
make test           # Run quick tests locally (excludes container build tests)
make test-all       # Run all tests locally

# Security
make fips-check     # Verify FIPS mode in the container
make security-scan  # Run security scan on the image

# Information
make help           # Show all available commands
make info           # Show environment information
make version        # Show Makefile version
```

## Environment Variables

Set via the host environment, `~/.lmer/.env`, or a project-local `.env` file:

- `OPENSSL_FIPS=1` - Enable FIPS mode in OpenSSL
- `PYTHONHASHSEED=0` - Deterministic hashing
- `CLAUDE_CONTAINER=true` - Container detection flag
- `CONTAINER_LIMITS` - **(derived, not settable)** Resource limit info (e.g. `CPU:2cores Memory:2GiB Processes:32000`), composed at shell startup by `Ctl/container/container-limits.sh` from the container's own cgroup (v1 or v2), so it always reflects the limits actually applied — `LMER_CPUS`, `LMER_MEMORY` and `LMER_PIDS_LIMIT` reach it automatically. Any inherited value is overwritten. A limit the kernel does not enforce reads as `unlimited`; a value the cgroup does not expose reads as `unknown`. It is a display string for a human reader, not a machine interface — code that needs a number should read the cgroup files directly. Running the script instead of sourcing it prints the current value
- `LMER_WORK_REPO_TOKEN` - Provider-agnostic dedicated work-repo token (highest priority for work-repo lookups)
- `GITLAB_TOKEN_*`, `GITLAB_TOKEN` - GitLab tokens (host-specific via sanitized hostname suffix, plus generic fallback)
- `GH_TOKEN`, `GITHUB_TOKEN` - GitHub tokens (consulted for `github.com`, `*.github.com`, `*.ghe.com` hosts)
- `ANTHROPIC_API_KEY` - Anthropic API key: Claude without a subscription login, and pi's Anthropic provider (set it in a `.env` file; a host-shell export is not forwarded into the container)
- `LMER_HARNESS` - Agent harness the session runs (`claude` default; `codex`, `pi`, `agy`). Each built-in harness CLI is a runtime addon mounted at session start, not baked into the image; see [HARNESSES.md](./HARNESSES.md)
- `OPENAI_API_KEY`, `GEMINI_API_KEY`, ... - Provider API keys for non-claude harnesses (forwarded from `.env` like any other variable)

Git repository credentials cross the container boundary only long enough for
the clone entrypoint to write mode-`0600` session files named
`~/.git-credentials-{host}-*`. Every container-internal lmer-created clone uses
a clean URL plus a non-secret `credential.helper` reference to its file. The
clean URL becomes the remote; the helper reference remains for later fetches
and pushes; no token is written to repository config or placed in Git argv.
Separate files preserve different target/work/auxiliary credentials on the same
host. In addition, the entrypoint exports session-only host-level fallback
`GIT_CONFIG_*` helpers (`credential.https://{host}.helper` pointing to mode-`0600`
`~/.git-credentials-host-{host}-*` files, without `useHttpPath=true`) for forge
tokens present in the session environment (`GITLAB_TOKEN_*`, `GH_TOKEN`/`GITHUB_TOKEN`,
and issuing-host-scoped `GITLAB_TOKEN`), so same-host private dependencies fetched
by `uv sync` or `pip` authenticate without weakening per-repo token isolation
(repo-local `useHttpPath=true` + `helper =` entries still take precedence) and
without modifying `~/.gitconfig`. Operator-owned `--checkout` and service-mode bind mounts, including
secondary-clone subdirectories beneath them, never receive container-only
repository config or remote rewrites. Fresh secondary clones on those mounts
use the session file only through process-scoped Git config. The entrypoint only
scrubs the corresponding retained environment URL.

### How the environment reaches the container

No environment **value** is ever placed in the `podman run` / `podman create` command
line. `/proc/<pid>/cmdline` is world-readable, so a `-e NAME=value` argument
exposes the value to every user on the host for as long as the session runs
— and the launch environment may transiently carry a resolved work-repo
credential, git forge tokens and the FastAPI bearer token.

The CLI uses two transports (`runtime.build_container_env`):

- **`--env-file`** for everything the line-oriented env-file format carries
  faithfully. The file is written mode `0600` inside a mode `0700` temporary
  directory and deleted once the run command returns.
- **A bare `-e NAME` inheritance marker** for everything else — overwhelmingly
  values containing a newline or carriage return, which an env file cannot
  represent: a multi-line `--prompt`/`--answer`, or Slack thread text. Podman
  reads such a value from the client's own environment, and
  `/proc/<pid>/environ` is mode `0400`, readable only by its owner.

There is no third transport, and no inline fallback — that form is the exposure
this design removes. Two things **abort the launch** instead, each with a
message naming the variable and the reason, value redacted:

- **A name or value no leg can deliver.** A NUL byte (`execve` truncates a
  value, the marker leg raises out of `subprocess`, and an env file would carry
  the raw byte into a name), or bytes that are not valid UTF-8 — refusing
  loudly beats corrupting quietly.
- **A name no bare marker can express**, when the env file cannot take it
  either: an empty name, one containing `=`, or one ending in `*`
  (podman glob-expands a trailing `*`). Also a name the runtime client reads
  from its own environment — `PATH`, `HOME`, `TMPDIR`, the client/proxy/TLS
  variables — whose value *also* contains a newline, since overriding those
  would break the client itself. That reserved list is explicit and narrow on
  purpose: it gates a hard abort, so completeness there is a functional
  convenience, not a security boundary (a name missing from it can only
  corrupt the client's environment, never leak a value).

Several shapes are **routed to the marker leg rather than rejected** so they
pass identically regardless of env-file parser quirks:

- a name an env file could misread or strip: `#`-prefixed, leading whitespace,
  or containing a space or tab (the marker leg passes such names verbatim);
- a name a bare marker handles fine despite looking odd: leading `-`, interior
  `*`;
- an encoded `NAME=value` line at or over **64 KiB**, the token limit from Go's
  `bufio.Scanner` (the marker leg's ceiling, `MAX_ARG_STRLEN` = 128 KiB, is
  twice as generous). The measurement is on the encoded line, not the value, so
  a multibyte value is counted as the parser counts it.

Three consequences worth knowing:

- The verbose `Running: …` line prints the full run command and no longer
  contains any environment value. The one inline `-e` you may still see is
  `SSH_AUTH_SOCK=/ssh-agent` from the SSH-agent mount — a fixed container-side
  socket path, not a forwarded value.
- The env file is removed in the launch path's `finally`, and a `SIGTERM`
  handler deletes it too, so a reaped session (systemd `KillMode=control-group`,
  an orchestrator, a session reaper) still cleans up. That handler deliberately
  does **not** raise: unwinding would pass through `subprocess.call`'s bare
  `except: p.kill()` and SIGKILL the runtime client, and in a non-TTY spawn the
  client forwarding `SIGTERM` is what stops the container (`--sig-proxy` is
  non-TTY-only) — with `--rm` removal being daemon-side and conditional on that
  exit, killing the client would leave a container running. It cleans up, then
  restores the default disposition and re-raises the signal at itself, so
  process semantics are exactly as if no handler existed. Only a `SIGKILL` of
  `lmer` itself can leave a `lmer-env-*` directory behind in `$TMPDIR`. It is
  owner-only; delete it if you find one.
- Hosts that ran an earlier build may hold stale `lmer-env-*` directories from
  sessions killed before this landed. They are owner-only and safe to delete.

## Building for Production

For production deployments:

```dockerfile
# Add to Containerfile
RUN pip install --no-cache-dir -r fips-requirements.txt && \
    pip freeze > /tmp/locked-requirements.txt

# Security scanning
RUN dnf install -y openscap-scanner && \
    oscap xccdf eval --profile xccdf_org.ssgproject.content_profile_stig \
    /usr/share/xml/scap/ssg/content/ssg-ol9-ds.xml || true
```

## Troubleshooting

### FIPS Mode Not Enabled

If FIPS mode isn't enabled:
```bash
# Inside container as root
sudo fips-mode-setup --enable
# Restart container
```

### Cryptography Errors

If you see "ValueError: error:0308010C:digital envelope routines::unsupported":
- The algorithm isn't FIPS-approved
- Use SHA-256/SHA-512 instead of MD5/SHA-1
- Check `openssl list -cipher-algorithms` for approved ciphers

### Permission Issues

```bash
# Podman handles permissions automatically with --userns=keep-id
# If issues persist, check SELinux contexts:
ls -Z /path/to/mount
# Fix SELinux context if needed:
chcon -Rt container_file_t /path/to/mount
```

**Note**: See the "User ID and Permissions" section above for details on how user IDs are handled at build and runtime.

### Podman Socket Issues

If you encounter issues with the podman socket (e.g. when using service mode):

1. Ensure the podman socket is running:
   ```bash
   systemctl --user start podman.socket
   ```

2. Check the socket path:
   ```bash
   podman info --format '{{.Host.RemoteSocket.Path}}'
   ```

3. Verify the socket exists:
   ```bash
   ls -l /run/user/$(id -u)/podman/podman.sock
   ```

### SELinux Issues (Podman)

Podman applies SELinux labels (`:Z`/`,z`) to bind mounts automatically. If you encounter permission issues:

1. Check SELinux status:
   ```bash
   sestatus
   ```

2. Check volume context:
   ```bash
   ls -Z /path/to/mounted/volume
   ```

3. Temporarily disable SELinux enforcement (not recommended for production):
   ```bash
   sudo setenforce 0
   ```

4. Fix SELinux context:
   ```bash
   chcon -Rt container_file_t /path/to/mount
   ```

### Runtime Detection Issues

If the wrong runtime is detected:

1. Check that Podman is installed and on `PATH`:
   ```bash
   command -v podman
   ```

2. Ensure any legacy `LMER_CONTAINER_RUNTIME` override is unset or set to `podman` in `~/.lmer/.env` (and exported, for `make`).

## Performance Considerations

- **Podman**: Rootless by default, running containers safely without a privileged root daemon
- **RAM-backed `/tmp`**: Default `--tmpfs /tmp` (`rw,exec,nosuid,nodev,mode=1777`, capped at 50% of container `--memory` when `--memory` is active; skipped by default without a `--memory` cap unless explicitly opted in) avoids XFS/overlay `fsync` stalls during test suites and temp-file churn; keep container `--memory` sized for both workloads and `/tmp` usage, or opt out with `LMER_TMPFS_TMP=0`
- Supports resource limits (CPU, memory, PIDs) via cgroup v2 delegation (`Delegate=cpu cpuset io memory pids`)
- Automatic layer caching for container builds

## Security Benefits

### Podman Advantages

1. **Rootless**: Runs without root daemon
2. **No daemon**: Each container is a child process
3. **systemd integration**: Better process management
4. **SELinux**: Enhanced security contexts by default
5. **User namespace**: Better isolation by default

## Integration with CI/CD

```yaml
# .gitlab-ci.yml example
test:
  image: lmer
  script:
    - source .venv/bin/activate
    - pytest tests/ --cov=. --cov-report=xml
    - pre-commit run --all-files
```

## Container Image Details

- **Base Image**: `oraclelinux:9-slim-fips` (with Python 3.14)
- **Image Name**: `lmer`
- **Container Name**: ephemeral (named per-run by `lmer`)
- **User**: `developer` (non-root)
- **Working Directory**: `/workspace` (default), `/home/developer/Agents/global` (development)

### Multi-Stage Image Variants (`--variant` / `LMER_IMAGE_VARIANT`)

`Containerfile` defines three progressive build targets so routine sessions stay minimal:

| Variant | Tag Suffix | Contents |
|---------|------------|----------|
| `base` (default) | *(none, e.g. `lmer:dev-<hash>`)* | Bare-minimum OL9 FIPS, Python 3.14, git, curl, jq, openssl, `gh`, `glab`, `uv`, and the `/Agents/global/.venv` runtime |
| `dev` | `-dev` | Adds compilers (`gcc`, `gcc-c++`, `make`, `python3.14-devel`, `openssl-devel`) and interactive utilities (`vim`, `tmux`, `tree`, `ag`, `wget`, `procps-ng`) |
| `browser` | `-browser` | Adds X11/Xvfb/GTK/Mesa/NSS shared libraries, `chrome-agent==0.5.8`, and the `/usr/bin/chromium -> /opt/addons/chromium/bin/chromium` shim (auto-attaches the `chromium` + `node` addons) |

Select at launch via `--variant <base|dev|browser>` or `LMER_IMAGE_VARIANT`, and build locally via `lmer build --variant <base|dev|browser|all>`.

### Runtime OCI Overlay Addons (`--addon` / `--no-addon` / `--addon-pull`)

Harnesses and large optional runtimes live in standalone `FROM scratch` OCI overlay images published at `ghcr.io/lmer2/addons/<name>:latest` (`https://github.com/lmer2/addons`), mounted read-only into `/opt/addons/<name>` (`--mount=type=image,...,rw=false`). `Containerfile.addons` holds only the version-coupled `platform` target. `Ctl/container/entrypoint.sh` and `~/.bashrc` automatically wire `/opt/addons/*/bin` onto `PATH` and source `/opt/addons/*/env.sh`.

| Addon | Auto-selected when | Dependencies | Contents |
|-------|--------------------|--------------|----------|
| `node` | Any node-dependent addon is selected | *(none)* | Node.js 24 LTS runtime |
| `claude` | Session or `--agents` harness is `claude` | *(none)* | Vanilla native Claude Code CLI (no preinstalled plugins) |
| `codex` | Session or `--agents` harness is `codex` | `node` | OpenAI Codex CLI |
| `pi` | Session or `--agents` harness is `pi` | `node` | `pi-coding-agent` CLI |
| `agy` | Session or `--agents` harness is `agy` | *(none)* | Google Antigravity CLI native binary |
| `chromium` | `--variant browser` (or explicit `--addon chromium`) | `node` | Playwright CLI + Chromium binary |
| `service` | `--service` or `--service-group` | *(none)* | `podman-remote` client (`podman` symlink) |

Freshness & auto-pull:
- `LMER_ADDON_PULL` (or `--addon-pull`): `daily` (default — refreshes floating addons older than 24h using cached timestamps under `~/.lmer/addon-pulls/`, falling back with a warning and a 1-hour backoff to the cached local image on failure), `missing`, `always`, or `never`.
- `LMER_ADDON_SOURCE`: `auto` (default — builds an addon locally when `Containerfile.addons` defines that target, otherwise pulls from `ghcr.io/lmer2/addons/<name>:latest` or the versioned image registry), `local`, or `registry`.
- `LMER_ADDONS` / `LMER_NO_ADDONS`: comma-separated addons to add or suppress (paired with `--addon` / `--no-addon`).
- Pull standalone addons or build `Containerfile.addons` targets explicitly with `lmer build --addon <name|all>` or `lmer build --addons-only --addon all`.

## Notes

- Container includes all enforcement hooks
- Git operations work within container
- Pre-commit hooks are installed automatically
- All rule modules are available
- Tests run in FIPS-compliant environment
- LMER (LLM Environment Runtime) provides safe execution with resource limits
- Container automatically detects and mounts global rules for safety checks
