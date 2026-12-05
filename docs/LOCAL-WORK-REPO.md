# Local work repo

A local work repo is optional, and it is for people who don't want to set up
a hosted remote. With a GitHub or GitLab `LMER_WORK_REPO`, nothing on this
page applies, and nothing about how lmer uses that repo changes.

A local work repo is a bare git repository on the host that runs the
[platform](PLATFORM-QUICKSTART.md). The platform owns it. Sessions never see
its files: they clone, pull and push it through the platform, much as they
would through a forge. Concurrent sessions still take turns through git.

## Set it up

```bash
lmer work-repo init                 # creates ~/.lmer/work.git
echo 'LMER_WORK_REPO=~/.lmer/work.git' >> ~/.lmer/.env
lmer platform run                   # serves it to sessions
```

`lmer work-repo init [PATH]`:
- **Paths.** Accepts an absolute path, `~/...` or `file:///...` (not
  `~user/...`); the default is `~/.lmer/work.git`.
- **What it creates.** A bare repo with `HEAD` on `main`, mode `0700`, git's
  sample hooks removed, and three settings:
  - `receive.fsckObjects=true` and `transfer.fsckObjects=true`, so git checks
    every object a session pushes before the platform accepts it;
  - `receive.denyNonFastForwards=true`, so no push, forced or not, moves a
    branch to history that doesn't contain its current commit. The default
    branch (the one `HEAD` names) also can't be deleted, so its history
    can't be rewritten at all. Another branch can be deleted and re-created
    with other history, and a tag can be moved.
- **`.env`.** It prints the line to add and leaves the file alone.
- **Safe to re-run.** On an existing bare repo it re-applies those settings
  and keeps the history and any hooks you installed. A hook runs as part of
  the session's push and ends with it. One that leaves work running must
  detach it and drop its streams, `setsid cmd </dev/null >/dev/null 2>&1 &`.
  A job that keeps the hook's output open can hold the push open until the
  15-minute cap, after its refs are updated.
- **Refusals.** It refuses a non-empty directory that is not a bare repo, and
  a path containing `:` or `,`.

A launch never creates a work repo. It refuses, naming the command that fixes
it, when:
- `LMER_WORK_REPO` names a path that doesn't exist, or that isn't a bare
  repository;
- the platform isn't running, or is serving a different repo.

With no forge host, nothing tells lmer which host a generic `GITLAB_TOKEN`
belongs to. Set `LMER_GITLAB_TOKEN_HOST` to the host your target repositories
live on, or use a per-host `GITLAB_TOKEN_<host>`. See
[AUTHENTICATION.md](AUTHENTICATION.md).

## How sessions reach it

`lmer platform run` notices that the work repo is local and starts a small
git server on a unix socket, `~/.lmer/platform/work-git/socket/git.sock`. With
a hosted work repo it starts nothing.

Each connection names one service on its first line: `git-upload-pack` (fetch
and clone) or `git-receive-pack` (push). The platform runs that service on the
repo, with the connection as its input and output.
- Anything else is refused, as is a line longer than 64 bytes or one not
  complete within 10 seconds. git prints the refusal as `remote error: ...`.
- The client never names a repo.
- The platform forces the three settings above on every service it runs,
  whatever the repo's own config says, refuses deleting the default branch
  (`receive.denyDeleteCurrent`), and caps a push at 1 GiB
  (`receive.maxInputSize`).
- At most 16 connections are served at once; a 17th is refused with
  `remote error: the platform's git server is busy`.
- A fetch idle for 2 minutes is dropped. After 15 minutes any connection's
  service is ended, with every process it started (`index-pack`, a hook). The
  same happens to every service in progress when the platform stops, and
  when it dies some other way: each service runs under a small guard that
  ends it when the platform's end of a pipe closes, which the kernel does on
  SIGKILL and an OOM kill too. A connection's slot is freed once those
  processes are gone, or after 10 seconds if one is stuck. A process that
  left the group (a hook's `setsid` job) is not waited for.
- Every connection is logged.

A session gets only the socket's directory, mounted read-only at
`/lmer-work-git`. Its `LMER_WORK_REPO` is
`ext::python3 /Agents/global/libexec/lmer-work-git %S`:
- the bridge sends the service git asks for and relays the rest;
- `/work` allows the `ext::` transport in its own config. No other repository
  in the session does.

No path of the repo, and no host path, enters the session.

The socket directory is open to any uid, so it works whatever user the
session runs as. Its parent, `~/.lmer/platform`, is owner-only on the host,
so no other host user can reach it.

### Why the platform owns it

A first design mounted the bare repo into sessions. A session that can write
a repo's files can plant hooks, symlinks or `objects/info/alternates`, and the
next process that runs git there follows them. Measured with git 2.52:
- a planted `post-receive` hook ran as the next pusher;
- a planted symlink plus alternates made the host's `git gc` delete every
  branch of an unrelated repository.

With the platform as the only process that opens the repo, sessions are
limited to the git protocol, as on a forge. Like a forge's protected default
branch, the default branch's history can't be rewritten by any push.

What remains:
- **Parsing.** The platform parses what sessions push, in a host process; that
  is the exposure of any self-hosted git server. The `fsckObjects` settings
  make git validate every object it receives.
- **Slots.** A push has no idle timeout. A session that opens 16 pushes and
  stays silent holds every slot for 15 minutes, and by reconnecting it can
  keep other sessions out for as long as it keeps doing that. Sharing the
  slots fairly would need the server to know which session a connection
  comes from, and it doesn't.

### The platform

- The platform's mirror and timesheet writer use the repo directly, by its
  path (a `~/...` value becomes a `file://` URL, which git can use).
- gc runs as usual: nothing untrusted writes the repo's files.
- Running the platform as a container
  ([PLATFORM-CONTAINER.md](PLATFORM-CONTAINER.md)):
  - the default `~/.lmer/work.git` and the socket ride the state mount;
  - a repo elsewhere must be mounted at the same path.
    `lmer platform --container` does that when `LMER_WORK_REPO` in its
    environment names one, and adds a note when `config.json`'s
    `work_repo_url` points outside its mounts.

## What works differently with no forge

- **`Run dir:` lines** (`work state set`, the resume brief) cite the
  repo-relative path, marked `(local work repo, no web link)`. The stop hook's
  push reminder, `work artifact` and the platform show no web links. The
  platform's own run view is the link.
- **Declared sources** (`sources:` in `_lmer.yaml`, or `sources.yaml`) are
  refused, whatever repo they name. They borrow the work repo's host and
  credential, and a local repo has neither. Use the env overrides
  `LMER_NAPKIN_REPO` and `LMER_TASKDEF_REPO` instead.
- **Napkin and taskdef repos** still need URLs. Only the work repo can be
  local.
- **The clone cache** skips the work repo.

## Limits

- **The platform must be running** for any session that uses a local work
  repo, whether the session was started from the platform or from a shell.
- **A platform restart** interrupts pushes in progress, however the platform
  ends. `work commit` retries, and a longer outage behaves like a forge
  outage. A hook's detached job is outside the push and is not ended.
- **One host.** Sessions must run beside the platform that owns the repo. For
  a team, or several hosts, move it to a hosted remote.
- **No copy elsewhere.** Unlike a forge, nothing keeps a second copy. Push to
  a second remote (below), or keep a `git clone --mirror` somewhere else.

## Moving to a hosted remote

Your history moves with a plain push:

1. Stop running sessions.
2. Create an **empty** repository on the forge.
3. `git --git-dir ~/.lmer/work.git push --mirror <url>`
4. In `~/.lmer/.env`, set `LMER_WORK_REPO=<url>` and `LMER_WORK_REPO_TOKEN`.
5. Delete the platform's mirror, `~/.lmer/platform/work`, or the path
   you set in `work_repo_mirror` / `LMER_PLATFORM_WORK_REPO_MIRROR`. It is a
   clone, not your history.
6. Restart the platform. It stops serving the local repo and clones the
   mirror from the new URL.

If you skip step 5, the platform refuses the old mirror and says to remove
it, as it does for any work-repo URL change. The local repo is left as it
was, so it serves as a backup.

The other direction works too:

```bash
git clone --mirror <url> ~/.lmer/work.git
lmer work-repo init ~/.lmer/work.git    # applies the settings; history kept
```
