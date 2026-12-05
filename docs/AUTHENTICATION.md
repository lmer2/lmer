# Container Authentication and SSH Setup

## Overview

This document describes how authentication works in containerized environments, covering SSH access for Git operations and Claude API authentication. It explains the different methods available, their security implications, and best practices.

---

## Table of Contents

1. [Container-Home Directory](#container-home-directory)
2. [SSH Authentication](#ssh-authentication)
3. [Git Token Authentication](#git-token-authentication)
4. [Claude API Authentication](#claude-api-authentication)
5. [Security Considerations](#security-considerations)
6. [Troubleshooting](#troubleshooting)

---

## Container-Home Directory

### What is Container-Home?

The `container-home` directory is a persistent storage location that preserves user configuration and data across container sessions. It's located at:
- **Global install**: `~/.lmer/container-home/`
- **Development repo**: `<repo_root>/container-home/`

### Directory Structure

When first created, `container-home` includes:
```
container-home/
├── .ssh/          # SSH configuration (config, known_hosts)
├── .config/       # Application configurations
├── .local/share/  # Application data
├── .bash_history  # Shell command history
└── .gitconfig     # Git configuration
```

### Initial Setup

On first run, LMER automatically:
1. Creates the directory structure
2. Copies SSH configuration files (`config`, `known_hosts`) from `~/.ssh/`
3. Copies Git configuration from `~/.gitconfig`
4. Creates shell history file
5. **Does NOT copy SSH private keys** (for security)

### SSH Directory Implications

The `.ssh` directory in `container-home` is mounted into the container at `/home/developer/.ssh` with read-write access. This means:

- **SSH config files persist** across container sessions
- **Known hosts** are preserved, avoiding repeated host key verification
- **Private keys are NOT automatically copied** - you must either:
  - Use SSH agent forwarding (recommended)
  - Manually copy specific keys (less secure)

### Mounting Behavior

```python
# From container_home.py
ssh_dir = container_home / ".ssh"
if ssh_dir.exists():
    # Mounted as: /home/developer/.ssh:rw
    args += ["-v", f"{ssh_dir}:/home/developer/.ssh:rw{se}"]
```

**Important**: The SSH directory is mounted read-write, allowing you to:
- Add SSH keys manually if needed
- Update SSH config files
- Add new known hosts entries

---

## SSH Authentication

### Method 1: SSH Agent Forwarding (Recommended)

SSH agent forwarding is the **preferred method** for accessing Git repositories in containers. It provides secure, temporary access without copying private keys.

#### How It Works

1. **Automatic Detection**: When you run `lmer`, it checks if `SSH_AUTH_SOCK` is set in your environment
2. **Socket Mounting**: If found, it mounts your SSH agent socket into the container at `/ssh-agent`
3. **Environment Variable**: Sets `SSH_AUTH_SOCK=/ssh-agent` inside the container
4. **Transparent Access**: Git and SSH commands automatically use your host keys

#### Setup Instructions

**1. Ensure SSH Agent is Running on Host**
```bash
# Check if agent is running
echo $SSH_AUTH_SOCK

# If empty, start the agent
eval $(ssh-agent)

# Add your keys
ssh-add ~/.ssh/id_rsa
ssh-add ~/.ssh/id_ed25519

# Verify keys are loaded
ssh-add -l
```

**2. Run LMER**
```bash
# SSH agent will be automatically forwarded
lmer --no-task --exec -- bash

# You'll see this message if agent is detected:
# ✅ SSH agent forwarding enabled
```

**3. Test Inside Container**
```bash
# Test SSH access to Git providers
ssh -T git@github.com
ssh -T git@gitlab.com

# Clone private repositories
git clone git@github.com:your-org/private-repo.git
```

#### Implementation Details

From `mounts.py`:
```python
ssh_sock = os.environ.get("SSH_AUTH_SOCK")
if ssh_sock:
    # Mount agent socket read-only
    args += ["-v", f"{ssh_sock}:/ssh-agent:ro", "-e", "SSH_AUTH_SOCK=/ssh-agent"]
    ssh_agent_enabled = True
```

**Key Points**:
- Socket is mounted **read-only** for security
- Access is **session-based** - only available while host agent is running
- **No keys stored** in container - private keys never leave the host
- **Automatic cleanup** - no keys remain after container exit

#### SSH Config for Agent Forwarding

If you have multiple SSH keys, configure which one to use:

```bash
# In container-home/.ssh/config
Host github.com
    IdentityAgent /ssh-agent
    IdentitiesOnly yes
    IdentityFile ~/.ssh/id_ed25519  # Optional: specify key
```

### Method 2: Manual Key Copy (Less Secure)

If you prefer not to use agent forwarding, you can copy SSH keys into `container-home`:

```bash
# Copy specific keys
cp ~/.ssh/id_rsa* container-home/.ssh/
chmod 600 container-home/.ssh/id_rsa

# Copy public key too
cp ~/.ssh/id_rsa.pub container-home/.ssh/

# Then run lmer normally
lmer --no-task --exec -- bash
```

**Security Implications**:
- ⚠️ **Private keys are stored on disk** in container-home
- ⚠️ **Keys persist** across container sessions
- ⚠️ **Less secure** than agent forwarding
- ✅ **Works offline** - doesn't require host SSH agent

**Best Practice**: Only copy keys if absolutely necessary, and consider using deploy keys for CI/CD scenarios.

---

## Git Token Authentication

LMER can authenticate HTTPS git operations against GitLab **and GitHub** hosts using personal-access tokens. This is an alternative to SSH authentication and is particularly useful in environments where SSH agent forwarding is not available.

The environment-variable names in this section retain their historical `GITLAB_TOKEN_…` prefix (the lookup logic predates GitHub support), but the per-host variant is provider-agnostic — `GITLAB_TOKEN_github_com` is a valid name for a GitHub PAT.

### Token Environment Variables

Tokens are resolved in the following priority order.

#### For the Work Repository (highest to lowest)

1. **`LMER_WORK_REPO_TOKEN`** — provider-agnostic dedicated work-repo token. Recommended.
2. **`GITLAB_TOKEN_worklog`** — deprecated; honored as a fallback for existing setups.
3. Host-specific tokens (see below).
4. For GitHub hosts only: `GH_TOKEN`, then `GITHUB_TOKEN`.
5. **`GITLAB_TOKEN`** — last resort, and only for its issuing host (see below).

#### For All Other Repositories (highest to lowest)

1. **`GITLAB_TOKEN_{suffix}`** — host-specific token (see suffix resolution below).
2. For GitHub hosts only: `GH_TOKEN`, then `GITHUB_TOKEN`.
3. **`GITLAB_TOKEN`** — last resort, and only for its issuing host (see below).

#### The Generic `GITLAB_TOKEN` Is Scoped to One Host

The generic token applies **only** to the host that issued it: `LMER_GITLAB_TOKEN_HOST` when set, otherwise the host in `LMER_WORK_REPO`. Any other host — and every host when neither is available — falls through to "no token" with a one-time stderr notice, so a GitLab PAT is never sent to `github.com` or another third party. Give such a host its own `GITLAB_TOKEN_{suffix}`, or let the clone run anonymously. The steps above it are unaffected.

GitHub-host detection covers `github.com`, `*.github.com`, and `*.ghe.com` (GitHub Enterprise Cloud). GitHub Enterprise Server on a custom domain is not auto-detected — set a per-host `GITLAB_TOKEN_<suffix>` for those.

### Host Suffix Resolution

The `{suffix}` is the sanitized hostname: lowercase, with each dot replaced by `_` and each hyphen by `__`. Hostnames contain no underscores and no empty labels, so no two hosts share a suffix. The same rule names `GH_TOKEN_<suffix>` (github-review) and `LMER_CI_BASELINE_TOKEN_<suffix>` (the CI baseline).

| Host | Suffix | Environment Variable |
|---|---|---|
| `git.example.com` | `git_example_com` | `GITLAB_TOKEN_git_example_com` |
| `git-example.com` | `git__example_com` | `GITLAB_TOKEN_git__example_com` |
| `gitlab.myorg.com` | `gitlab_myorg_com` | `GITLAB_TOKEN_gitlab_myorg_com` |
| `github.com` | `github_com` | `GITLAB_TOKEN_github_com` |

Hyphens used to become a single `_`, so `git-example.com` read `GITLAB_TOKEN_git_example_com`, the variable set for `git.example.com`, and was sent that host's token. A hyphenated host's old name is now refused, never read, with a one-time stderr notice:

```
⚠️  GITLAB_TOKEN_git_example_com not used for git-example.com: that name now means git.example.com only — if it holds the token for git-example.com, rename it to GITLAB_TOKEN_git__example_com
```

Names of hosts without hyphens are unchanged.

Rename, don't just add: until the old variable is deleted it still names `git.example.com`, so a token stored there for `git-example.com` is sent to `git.example.com` whenever lmer talks to that host.

### Example .env Configuration

```bash
# Provider-agnostic dedicated work-repo token (recommended; works for
# GitLab, GitHub, and self-hosted). Highest-priority lookup for the work repo.
LMER_WORK_REPO_TOKEN=<your-pat>

# GitHub fallback tokens (used for github.com / *.github.com / *.ghe.com)
GH_TOKEN=ghp_xxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxxx

# Host-specific tokens (lookup uses the sanitized hostname as suffix)
GITLAB_TOKEN_git_example_com=glpat-yyyyyyyyyyyyyyyyyyyy      # For git.example.com
GITLAB_TOKEN_gitlab_myorg_com=glpat-zzzzzzzzzzzzzzzzzzzz     # For gitlab.myorg.com

# Generic token (lowest priority, and only for the host that issued it —
# LMER_GITLAB_TOKEN_HOST, defaulting to the LMER_WORK_REPO host)
GITLAB_TOKEN=glpat-aaaaaaaaaaaaaaaaaaaaaa
LMER_GITLAB_TOKEN_HOST=git.example.com
```

### Container Credential-File Behavior

When a token is available, LMER still resolves it on the host with the
precedence above and converts SSH clone targets to HTTPS. The credentialed URL
form is only transient transport into the clone boundary:

```
# Original (SSH)
git@github.com:owner/work.git

# Transient resolved form
https://oauth2:<token>@github.com/owner/work.git

# URL passed to git and stored as origin
https://github.com/owner/work.git
```

The `oauth2:` username works for both GitLab and GitHub — GitHub ignores the basic-auth username when the password is a valid PAT.

Immediately before each container-side clone, lmer moves the userinfo into a
session-local `~/.git-credentials-{host}-*` file created with mode `0600`.
This includes password-style (`oauth2:<token>@`) and username-only
(`<token>@`) HTTPS userinfo; SSH's protocol username (`ssh://git@`) is not a
credential and remains unchanged.
Clone-time Git configuration references that file and uses the clean URL. The
new repository retains only the non-secret credential-helper file reference,
so later fetches and pushes continue to authenticate while:

- the token is absent from Git process arguments;
- `git remote -v` shows a clean URL; and
- `.git/config` contains no token.

Each resolved repository credential gets its own session file. Dedicated work,
napkin, or taskdef credentials therefore remain distinct even when those
repositories share a host. The files live only in the session container and are
removed with it.

Only container-internal clones lmer creates and owns receive the repository-local
helper reference or a clean-remote migration. A checkout supplied with
`--checkout`, including a service-mode bind mount, keeps its existing remotes and
local credential config byte-for-byte; the same rule covers secondary-clone
subdirectories beneath that host mount. Fresh secondary clones there use the
session file only through process-scoped Git config. Lmer removes userinfo from
the URL retained in the agent's environment. Declared-source checks in
`bin/doctor` attach a disposable mode-`0600` copy of the work-repo session file,
so private sources remain checkable without letting Git approve or reject a
credential in the live file or putting it back into an environment URL or
repository config.

### Fallback to SSH

If no token is found for a host:
- The original SSH URL is preserved.
- SSH agent forwarding is used (if available).
- No automatic retry with SSH if HTTPS auth fails.

### Prefer SSH Over Tokens

To force SSH authentication even when tokens are available, set:

```bash
REPO_AUTH_PREFER_SSH=1
```

Accepted values: `1`, `true`, `yes` (case insensitive).

When set, LMER will:
- Skip all token lookups for URL conversion.
- Preserve original SSH URLs.
- Rely on SSH agent forwarding for authentication.

This is useful when:
- Your SSH setup is more reliable than token auth.
- You want consistent authentication across all repos.
- You're debugging token-related issues.

### Token Precedence Summary

```
Work Repo Clone:
  1. LMER_WORK_REPO_TOKEN
  2. GITLAB_TOKEN_worklog          (deprecated)
  3. GITLAB_TOKEN_{host-suffix}
  4. GH_TOKEN, then GITHUB_TOKEN   (github.com / *.github.com / *.ghe.com only)
  5. GITLAB_TOKEN                  (issuing host only — see below)
  6. (No token) → Use SSH

Target Repo Clone:
  1. GITLAB_TOKEN_{host-suffix}
  2. GH_TOKEN, then GITHUB_TOKEN   (github.com / *.github.com / *.ghe.com only)
  3. GITLAB_TOKEN                  (issuing host only — see below)
  4. (No token) → Use SSH

Issuing host = LMER_GITLAB_TOKEN_HOST, else the host in LMER_WORK_REPO.
Any other host: no token, plus a one-time stderr notice.
```

### Troubleshooting

#### 404 Errors from the Git Host

A 404 error often indicates an authentication issue rather than a missing resource:

```bash
# Check which tokens are set: names only, never values (never `env | grep`)
compgen -e | grep -E 'GITLAB_TOKEN|GH_TOKEN|GITHUB_TOKEN|LMER_WORK_REPO_TOKEN'

# Verify a GitLab token works (replace with your host and variable)
curl -H "PRIVATE-TOKEN: $GITLAB_TOKEN_git_example_com" https://git.example.com/api/v4/user

# Verify a GitHub token works
curl -H "Authorization: Bearer $GH_TOKEN" https://api.github.com/user
```

#### Wrong Token Used

If the wrong token is being used, check:
1. The sanitized hostname suffix (dots become `_`, hyphens `__`).
2. Whether you intended a work-repo lookup but the work-repo token vars aren't set.

#### The Generic `GITLAB_TOKEN` Was Refused

A clone or API call that runs unauthenticated while `GITLAB_TOKEN` is set means the host asking is not the token's issuing host. LMER says so once, on stderr:

```
⚠️  GITLAB_TOKEN not used for github.com: issued for git.example.com — set GITLAB_TOKEN_github_com for this host
⚠️  GITLAB_TOKEN not used for git.example.com: issuing host unknown — set LMER_GITLAB_TOKEN_HOST or GITLAB_TOKEN_git_example_com
```

Two remedies, depending on which line you got:
- The generic token belongs to a host other than the work-repo host (or `LMER_WORK_REPO` is unset): export `LMER_GITLAB_TOKEN_HOST=<that host>`.
- You want *this* host authenticated with its own credential: set `GITLAB_TOKEN_{suffix}` for it. That is the only way a third-party host gets a token, and it is deliberate — the generic one is never widened.

#### Token Not Found

```bash
# LMER shows this message when no token is found:
# 🔑 No GitLab token found for git.example.com (work repo will use SSH)

# Ensure SSH agent is running as fallback
ssh-add -l
```

---

## Claude API Authentication

Claude can authenticate using two methods: a credentials file (mounted from the host — used by Claude.ai subscription users) or an API key (environment variable). Most users in our org use the subscription path, so the credentials file is typical and the API key is the alternative. The two methods are documented in numerical order below for historical reasons; see the [Recommended Setup](#recommended-setup) at the bottom for which to choose.

### Method 1: API Key via Environment Variable

The simplest method uses the `ANTHROPIC_API_KEY` environment variable.

#### Setup

Put `ANTHROPIC_API_KEY=<your key>` in `~/.lmer/.env`; lmer forwards variables
from that file into the container:

```bash
# ~/.lmer/.env
ANTHROPIC_API_KEY=<your key>
```

An `export ANTHROPIC_API_KEY=...` in your host shell (or `~/.bashrc`) does
**not** reach the container: only variables from `.env` files (or a preset's
`env`), plus the explicit passthrough list in the CLI, are forwarded.

#### Verification

```bash
lmer --no-task --exec -- bash

# Inside container: check the key is set without printing it
test -n "$ANTHROPIC_API_KEY" && echo set

# Test Claude CLI
claude --version
claude chat "Hello"  # Should authenticate successfully
```

### Method 2: Credentials File (Mounted from Host)

Claude can also authenticate using credential files mounted from your host home directory.

#### Credential File Locations

Claude looks for credentials in these locations (in order):
1. `~/.claude/.credentials.json` (primary)
2. `~/.claude.json` (alternative)

#### LMER Implementation

LMER mounts credential files **selectively** to avoid ownership issues. The
files to mount come from the active harness's registry entry
(`src/lmer_cli/harness.py`); for the default claude harness:

```python
# From mounts.py - build_user_mounts(runtime, harness)
for cred in harness.credential_mounts:      # claude: ~/.claude/.credentials.json, ~/.claude.json
    host_file = home / cred.host_path
    if host_file.exists():
        args += ["-v", f"{host_file}:{cred.container_path}:{cred.mode}{se}"]
```

**Key Points**:
- Only individual **credential files** are mounted (never whole config directories)
- Avoids ownership/permission issues with other `.claude` subdirectories
- Alternative harnesses mount their own files the same way — codex:
  `~/.codex/auth.json`, pi:
  `~/.pi/agent/auth.json` and `~/.pi/agent/models.json` (custom
  provider/model registry, e.g. local llama.cpp endpoints). Provider API
  keys (`OPENAI_API_KEY`, `ANTHROPIC_API_KEY`, …) can be supplied via
  `.env` instead. See [HARNESSES.md](./HARNESSES.md#authentication).
- User-installed harnesses declare their credential files in their
  manifest's `credential_mounts` (home-relative host paths, mounted through
  the same mechanism). See
  [HARNESSES.md](./HARNESSES.md#user-installed-harnesses).

#### Docker Compose Implementation

Docker Compose mounts the **entire `.claude` directory**:

```yaml
volumes:
  # Mount Claude configuration for authentication
  - ${HOME}/.claude:/home/developer/.claude:rw
  - ${HOME}/.config/claude:/home/developer/.config/claude:rw
```

**Difference**: Docker Compose mounts the full directory (read-write), while LMER mounts only individual files — read-write for credential files that self-refresh (tokens), read-only for hand-authored config such as pi's `models.json` (per-mount `mode` in the harness registry).

#### Verification

The `claude-runner.sh` script checks for credentials:

```bash
# Check if credentials file exists
if [ -f "$HOME/.claude/.credentials.json" ]; then
    echo "✅ Credentials found in .claude/"
else
    echo "❌ No credentials found at $HOME/.claude/.credentials.json"
fi

# Check for .claude.json
if [ -f "$HOME/.claude.json" ]; then
    echo "✅ Claude config found at ~/.claude.json"
fi
```

### Credential File Format

The `.credentials.json` file typically contains:

```json
{
  "apiKey": "your-api-key-here",
  "organizationId": "optional-org-id"
}
```

Or in `.claude.json`:
```json
{
  "claude_api_key": "your-api-key-here"
}
```

### Priority Order

Claude checks authentication in this order:
1. **Environment variable** `ANTHROPIC_API_KEY` (highest priority)
2. **Credentials file** `~/.claude/.credentials.json`
3. **Config file** `~/.claude.json`

---

## Security Considerations

### SSH Security

#### Agent Forwarding (Recommended)
- ✅ **No key storage** - private keys never copied to container
- ✅ **Read-only mount** - agent socket mounted read-only
- ✅ **Session-based** - access only while host agent is running
- ✅ **Automatic cleanup** - no keys remain after container exit
- ✅ **Forwarding isolation** - container can't access keys directly

#### Manual Key Copy
- ⚠️ **Keys stored on disk** - private keys persist in container-home
- ⚠️ **File permissions** - must ensure proper permissions (600)
- ⚠️ **Backup risk** - keys included if container-home is backed up
- ⚠️ **Key rotation** - requires manual updates

### Claude API Security

#### API Key (Environment Variable)
- ✅ **Not persisted** - key only in memory during session
- ✅ **Easy rotation** - update environment variable
- ⚠️ **Process visibility** - visible in process list
- ⚠️ **Logging risk** - may appear in logs if not careful

#### Credentials File
- ✅ **Read-only mount** - credentials file mounted read-only in LMER
- ⚠️ **File persistence** - credentials stored on host disk
- ⚠️ **Backup risk** - credentials included if `.claude` is backed up
- ⚠️ **Ownership issues** - Docker Compose mounts entire directory (rw)

### Best Practices

1. **Use SSH Agent Forwarding** for Git operations
2. **Prefer API Key** over credentials file when possible
3. **Rotate credentials regularly**
4. **Never commit credentials** to repositories
5. **Use deploy keys** for CI/CD scenarios
6. **Monitor credential access** in container logs
7. **Use read-only mounts** when possible

---

## Troubleshooting

### SSH Issues

#### Agent Not Detected

**Symptoms**: No "SSH agent forwarding enabled" message

**Solution**:
```bash
# On host, check agent
ssh-add -l

# Should show your keys, if not:
ssh-add ~/.ssh/id_rsa
```

#### Permission Denied

**Symptoms**: SSH operations fail with permission denied

**Solution**:
```bash
# Inside container, check agent is accessible
echo $SSH_AUTH_SOCK  # Should show: /ssh-agent
ls -la $SSH_AUTH_SOCK  # Should show socket file

# Check SSH config
cat ~/.ssh/config

# Verify key is loaded on host
ssh-add -l
```

#### Multiple Keys Not Working

**Symptoms**: Wrong key used for Git operations

**Solution**:
```bash
# Configure SSH config in container-home/.ssh/config
Host github.com
    IdentityAgent /ssh-agent
    IdentitiesOnly yes
    IdentityFile ~/.ssh/id_ed25519
```

### Claude Authentication Issues

#### API Key Not Working

**Symptoms**: Claude CLI fails to authenticate

**Solution**:
```bash
# Verify the key is in ~/.lmer/.env (a host-shell export does not reach the container)
grep -c '^ANTHROPIC_API_KEY=' ~/.lmer/.env  # Should print 1

# Check in container, without printing the key
lmer --no-task --exec -- bash
test -n "$ANTHROPIC_API_KEY" && echo set

# Test Claude CLI
claude --version
```

#### Credentials File Not Found

**Symptoms**: "No credentials found" message

**Solution**:
```bash
# Check credentials file exists on host
ls -la ~/.claude/.credentials.json
ls -la ~/.claude.json

# Verify mount inside container
lmer --no-task --exec -- bash
ls -la ~/.claude/.credentials.json
cat ~/.claude/.credentials.json  # Should show credentials
```

#### Ownership/Permission Issues

**Symptoms**: Cannot read credentials file

**Solution**:
```bash
# Check file permissions on host
ls -la ~/.claude/.credentials.json

# Fix permissions if needed
chmod 600 ~/.claude/.credentials.json

# For Docker Compose, ensure user ID matches
# Check container user
docker exec claude-cli-safe id

# Check host user
id
```

### Container-Home Issues

#### SSH Directory Not Created

**Symptoms**: `.ssh` directory missing in container-home

**Solution**:
```bash
# Manually create directory structure
mkdir -p container-home/.ssh
chmod 700 container-home/.ssh

# Copy SSH config files
cp ~/.ssh/config container-home/.ssh/
cp ~/.ssh/known_hosts container-home/.ssh/
chmod 600 container-home/.ssh/*
```

#### Keys Not Persisting

**Symptoms**: SSH keys disappear between container sessions

**Solution**:
```bash
# Verify container-home is mounted correctly
lmer --no-task --exec -- bash
ls -la ~/.ssh  # Should show your keys

# Check mount in container
mount | grep ssh

# Verify container-home path
# Should be: ~/.lmer/container-home/ (global) or <repo>/container-home/ (dev)
```

---

## Summary

### Quick Reference

| Method | SSH | Claude API | Security | Persistence |
|--------|-----|-----------|----------|-------------|
| **Agent Forwarding** | ✅ Recommended | N/A | ✅ High | ❌ Session-only |
| **Manual Key Copy** | ⚠️ Less secure | N/A | ⚠️ Medium | ✅ Persistent |
| **Credentials File** | N/A | ✅ Recommended (subscription users) | ⚠️ Medium | ✅ Persistent |
| **API Key (env var)** | N/A | ✅ Alternative | ✅ High | ❌ Session-only |

### Recommended Setup

**For SSH**:
1. Use SSH agent forwarding (automatic with LMER)
2. Configure `container-home/.ssh/config` for multiple keys
3. Only copy keys if absolutely necessary

**For Claude**:
1. If you have a Claude.ai subscription: run `/login` once on the host inside `claude` to populate `~/.claude/.credentials.json`; LMER mounts it automatically — no API key needed.
2. Otherwise, set `ANTHROPIC_API_KEY` in `~/.lmer/.env` (a host-shell export does not reach the container).
3. Ensure proper file permissions on credential files.

**For Both**:
1. Never commit credentials to repositories
2. Rotate credentials regularly
3. Use read-only mounts when possible
4. Monitor access in container logs

---

**Remember**: Security is paramount. Always prefer methods that don't persist sensitive data in containers, and use agent forwarding or environment variables when possible.
