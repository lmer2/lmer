# Container Runtime Support

This project provides a FIPS 140-2 compliant development environment using Oracle Linux 9, with support for both Docker and Podman container runtimes.

## Table of Contents

- [Quick Start](#quick-start)
- [Container Runtime Detection](#container-runtime-detection)
  - [Detection Implementation](#detection-implementation)
- [FIPS Compliance](#fips-compliance)
  - [What is FIPS 140-2?](#what-is-fips-140-2)
  - [Container Features](#container-features)
  - [Verification](#verification)
- [Runtime-Specific Differences](#runtime-specific-differences)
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
  - [Migration from Docker to Podman](#migration-from-docker-to-podman)
- [Performance Considerations](#performance-considerations)
- [Security Benefits](#security-benefits)
  - [Podman Advantages](#podman-advantages)
  - [Docker Advantages](#docker-advantages)
- [Integration with CI/CD](#integration-with-cicd)
- [Container Image Details](#container-image-details)
- [Notes](#notes)

## Quick Start

```bash
# Build the container image
make build

# Run lmer with Claude in a fresh container
make lmer

# Run tests locally
make test

# See all available commands
make help
```

## Container Runtime Detection

The system automatically detects which container runtime is available:

1. **`LMER_CONTAINER_RUNTIME` set**: Uses that runtime (`docker` or `podman`, trimmed and case-insensitive); errors if it is anything else or not on `PATH`
2. **Docker found**: Uses Docker (checked first)
3. **Podman found**: Uses Podman (fallback if Docker not found)
4. **Neither found**: Shows error message

**Note**: Without the override, Docker is checked first, so if both are installed Docker is used. To use Podman on such a host, add it to `~/.lmer/.env`, which `lmer`, `lmer build` and the platform daemon load themselves, so it also holds when a systemd-started daemon or listener launches them:

```bash
LMER_CONTAINER_RUNTIME=podman
```

The `Makefile`, `bin/lmer-reset` and `scripts/platform-container-run.sh` read only the process environment, so also `export LMER_CONTAINER_RUNTIME=podman` in the shell you run them from. The value names the host's runtime and stays on the host: lmer does not forward it into session containers, and the platform container helper sets it to `docker` inside, since both images ship only the docker client.

### Detection Implementation

All of these honor `LMER_CONTAINER_RUNTIME` first, under the same rule (trimmed, case-insensitive, `docker` or `podman` only), and otherwise detect:

- **Makefile**: Uses `command -v docker 2>/dev/null || command -v podman`. A bad value fails only the targets that run the runtime (`build`, `build-nocache`, `fips-check`, `info`, and `security-scan` when it falls back to the containerized trivy)
- **Python (`src/lmer_cli/runtime.py`)**: `detect_runtime()` checks `shutil.which("docker")` first, then `shutil.which("podman")`
- **Shell scripts** (`bin/lmer-reset`, `scripts/platform-container-run.sh`): Check `command -v docker` then `command -v podman`

## FIPS Compliance

### What is FIPS 140-2?

Federal Information Processing Standard (FIPS) 140-2 is a U.S. government standard that defines minimum security requirements for cryptographic modules. When enabled:

- Only FIPS-approved cryptographic algorithms are available
- Non-approved algorithms (MD5, RC4, etc.) are disabled
- Cryptographic operations are validated

### Container Features

1. **Oracle Linux 9** - Enterprise-grade Linux with FIPS support
2. **FIPS Mode Enabled** - Cryptographic operations restricted to approved algorithms
3. **Python 3.11** - With FIPS-compliant OpenSSL bindings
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

## Runtime-Specific Differences

### Build Commands

**Docker**:
- Uses `--cache-from` for layer caching
- Build command: `docker build --cache-from <image> -t <image> -f Containerfile .`

**Podman**:
- Handles caching automatically (no `--cache-from` needed)
- Build command: `podman build -t <image> -f Containerfile .`

**Note**: Both the Makefile and `build.py` detect the runtime and only pass `--cache-from` when using Docker. Podman caches layers automatically.

### User Namespace

**Podman**:
- Adds `--userns=keep-id` when the container user is non-root — the default `developer` case (in `src/lmer_cli/runtime.py`)
- Maintains user ID mapping in rootless mode
- Preserves file permissions and SSH agent access
- A root container user (`--root-userns`, or an explicit `--user 0:0`) skips `--userns=keep-id`: under the default rootless map container root already IS the invoking host uid, and skipping the remap avoids podman's whole-rootfs chown on a cold image (issue #351)
- That chown is pre-warmed after every build or pull — one throwaway keep-id container, so the minutes are spent in `lmer build` rather than in the first session start (`LMER_NO_PREWARM=1` opts out). Warmed images are recorded in `~/.lmer/remapped/<image-id>`, which is what lets a spawn tell a cold image from a warm one when a different process did the building (issue #384)
- `--root-userns` (env: `LMER_ROOT_USERNS`) is the supported opt-in for that fast path; it requires rootless podman and is refused under docker or a root-run podman. See `docs/LMER-CLI.md` for the security trade

**Docker**:
- Runs without `--userns=keep-id`
- Uses standard user mapping

### Socket Location

**Docker**:
- Socket: `/var/run/docker.sock` (requires root or docker group membership)

**Podman**:
- Socket: `/run/user/<uid>/podman/podman.sock` (user-specific, rootless)

### SELinux Support

**Podman**:
- Uses `:Z` or `,z` suffix on volume mounts for SELinux private labeling
- Required on SELinux-enabled systems (RHEL, Fedora, etc.)
- Implemented in `src/lmer_cli/mounts.py` via `selinux_opt()` function

**Docker**:
- No SELinux labeling suffix needed
- SELinux support depends on Docker daemon configuration

## Container Usage

### Development Workflow

1. **Build the image**
   ```bash
   make build
   ```

2. **Run lmer (Claude inside a fresh container)**
   ```bash
   make lmer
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

**Docker**:
- Uses the user ID from the image (set at build time)
- File permissions depend on matching host and container UIDs
- If UIDs don't match, you may need to fix permissions:
  ```bash
  sudo chown -R $(id -u):$(id -g) /path/to/mount
  ```

**Podman**:
- Uses `--userns=keep-id` for non-root container users — the default (in `src/lmer_cli/runtime.py`)
- Automatically maps your host UID/GID to the container user
- Works seamlessly even if container user has different IDs
- Better permission handling out of the box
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
make lmer           # Run lmer with Claude in a fresh container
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
- `CLAUDE_API_KEY` - Claude API key (if needed)
- `LMER_HARNESS` - Agent harness the session runs (`claude` default; `codex`, `pi` — all baked into the image; see [HARNESSES.md](./HARNESSES.md))
- `OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, `GEMINI_API_KEY`, ... - Provider API keys for non-claude harnesses (forwarded from `.env` like any other variable)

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

No environment **value** is ever placed in the `docker`/`podman run` command
line. `/proc/<pid>/cmdline` is world-readable, so a `-e NAME=value` argument
exposes the value to every user on the host for as long as the session runs
— and the launch environment may transiently carry a resolved work-repo
credential, git forge tokens and the FastAPI bearer token.

The CLI uses two transports (`runtime.build_container_env`):

- **`--env-file`** for everything the line-oriented env-file format carries
  faithfully. The file is written mode `0600` inside a mode `0700` temporary
  directory and deleted once the run command returns. Both docker and podman
  accept the flag.
- **A bare `-e NAME` inheritance marker** for everything else — overwhelmingly
  values containing a newline or carriage return, which an env file cannot
  represent: a multi-line `--prompt`/`--answer`, or Slack thread text. Both
  runtimes read such a value from the client's own environment, and
  `/proc/<pid>/environ` is mode `0400`, readable only by its owner.

There is no third transport, and no inline fallback — that form is the exposure
this design removes. Two things **abort the launch** instead, each with a
message naming the variable and the reason, value redacted:

- **A name or value no leg can deliver.** A NUL byte (`execve` truncates a
  value, the marker leg raises out of `subprocess`, and an env file would carry
  the raw byte into a name), or bytes that are not valid UTF-8 — docker's
  env-file parser runs `utf8.Valid` per line and rejects the whole file, and
  the client environment would silently substitute U+FFFD. Refusing loudly
  beats corrupting quietly.
- **A name no bare marker can express**, when the env file cannot take it
  either: an empty name, one containing `=`, or one ending in `*`
  (podman glob-expands a trailing `*`). Also a name the runtime client reads
  from its own environment — `PATH`, `HOME`, `TMPDIR`, the `DOCKER_*`/podman
  client variables, the proxy and `SSL_CERT_*` names — whose value *also*
  contains a newline, since overriding those would break the client itself.
  That reserved list is explicit and narrow on purpose: it gates a hard abort,
  so completeness there is a functional convenience, not a security boundary
  (a name missing from it can only corrupt the client's environment, never leak
  a value).

Several shapes are **routed to the marker leg rather than rejected**, because
they worked before #158 and must keep working — each verified against a real
docker client:

- a name an env file would misread: `#`-prefixed, or containing a space or tab
  (docker's env-file parser rejects those names outright, while podman's
  accepts them, so the outcome would be runtime-dependent);
- a name an env file would silently **rename**: one with leading whitespace,
  which docker strips (`unicode.IsSpace`, so NBSP/VT/FF/U+3000 too) before
  splitting on `=`. The marker leg passes such a name through verbatim.
  Whitespace *inside* a name other than a space or tab is left alone — docker
  parses it, so it takes the env-file leg like any other name;
- a name a bare marker handles fine despite looking odd: leading `-`, interior
  `*`;
- an encoded `NAME=value` line at or over **64 KiB**, the token limit both
  env-file parsers inherit from Go's `bufio.Scanner` — past it docker aborts
  with `bufio.Scanner: token too long`. The marker leg's ceiling
  (`MAX_ARG_STRLEN`, 128 KiB) is twice as generous. The measurement is on the
  encoded line, not the value, so a multibyte value is counted as the parser
  counts it.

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

**Docker**:
```bash
# Fix ownership from host
sudo chown -R $(id -u):$(id -g) .

# Or rebuild with matching user IDs (see User ID and Permissions section)
make build
```

**Podman**:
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

1. Check what's available:
   ```bash
   which docker podman
   ```

2. Force a specific runtime with `LMER_CONTAINER_RUNTIME` in `~/.lmer/.env` (and exported, for `make`):
   ```bash
   LMER_CONTAINER_RUNTIME=podman
   ```
   Images live in each runtime's own store, so rebuild (`lmer build` or `make build`) after switching.

### Migration from Docker to Podman

1. Export images:
   ```bash
   docker save lmer > image.tar
   ```

2. Import to Podman:
   ```bash
   podman load < image.tar
   ```

3. Update any Docker-specific configurations
4. Run lmer with podman explicitly if needed:
   ```bash
   podman run --rm -it lmer
   ```

## Performance Considerations

- **Podman**: Rootless by default, which may have slight performance overhead but provides better security isolation
- **Docker**: Requires daemon with root privileges, generally faster but less secure
- Both support resource limits (CPU, memory, PIDs)
- Both support layer caching for faster builds

## Security Benefits

### Podman Advantages

1. **Rootless**: Runs without root daemon
2. **No daemon**: Each container is a child process
3. **systemd integration**: Better process management
4. **SELinux**: Enhanced security contexts by default
5. **User namespace**: Better isolation by default

### Docker Advantages

1. **Mature ecosystem**: More third-party tools and integrations
2. **Performance**: Slightly faster in some scenarios
3. **Compatibility**: Better compatibility with older systems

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

- **Base Image**: `oraclelinux:9-slim-fips`
- **Image Name**: `lmer`
- **Container Name**: ephemeral (named per-run by `lmer`)
- **User**: `developer` (non-root)
- **Working Directory**: `/workspace` (default), `/home/developer/Agents/global` (development)

## Notes

- Container includes all enforcement hooks
- Git operations work within container
- Pre-commit hooks are installed automatically
- All rule modules are available
- Tests run in FIPS-compliant environment
- LMER (LLM Environment Runtime) provides safe execution with resource limits
- Container automatically detects and mounts global rules for safety checks
