# lmer

**lmer runs AI agents for you: each in its own sandbox, all of them in one place.**

Give lmer an issue, a merge request, or just a repository. It starts a throw-away
container, clones the code, and hands it to an agent ([Claude Code](https://docs.anthropic.com/en/docs/claude-code)
by default; [Codex](https://github.com/openai/codex), [pi](https://github.com/earendil-works/pi) and
[agy](https://antigravity.google/docs/getting-started?tab=cli) also work).
The agent works under a fixed set of house rules and asks you when it is unsure.
Its merge request then goes through review rounds until every point is settled,
and you end up with a mergeable MR, ready for you to merge. You watch and answer
from a web dashboard, a Slack or Matrix thread, or your terminal.

![The fleet view: every run across two projects, the ones that need you first](docs/images/fleet-view.png)

## What lmer does for you

- **Sandboxed.** Each agent runs in its own container; your machine and repo stay clean.
- **One dashboard.** See every run, answer questions and open terminals from the browser or your phone.
- **A supervisor.** Ratchet, the platform's built-in assistant, starts and watches runs for you and says what needs you. It can't write code itself.
- **Chat.** Start work from Slack or Matrix; questions and progress come back to the thread.
- **Your memory, in your repo.** Agent memory, run state, plans and reports live in a versioned git *work repo* you own, readable by any model or agent harness. Stopped runs pick up where they left off.
- **Rules and gates.** Every agent follows the same house rules ([AGENTS.md](AGENTS.md)), and commits go through checks.
- **Your workflows.** Write *taskdefs* (task instructions such as "work this issue to an MR") and share them with your team.
- **Solo or as a team.** Use it on your own, or share one work repo, taskdefs and rules so a whole team's agents work the same way.

Coming from herdr? See [how lmer compares](#coming-from-herdr).

## Getting started

The platform is a small daemon with a web UI. It starts and tracks sessions,
and runs Ratchet: an assistant you talk to (in the web chat, Slack or Matrix)
that starts runs for you, keeps an eye on them and tells you when one needs
you.

**You need:** `git`, [`uv`](https://docs.astral.sh/uv/), [Podman](https://podman.io/),
and a Claude Code login on this machine. Run `claude`, then `/login` inside it,
once. lmer mounts the resulting `~/.claude/.credentials.json` into each
session, so no API key is needed. For an API key instead, see
[API key instead of a subscription](#api-key-instead-of-a-subscription).

### 1. Create a work repo

lmer keeps its notes, run state and memory in a git repository you own. Create
an **empty** private repository on GitLab or GitHub, then point lmer at it with
a token that can read and write it:

```bash
mkdir -p ~/.lmer
cat >> ~/.lmer/.env <<'EOF'
LMER_WORK_REPO=https://gitlab.com/<you>/lmer-work.git
LMER_WORK_REPO_TOKEN=<token with read + write on that repo>
GITLAB_TOKEN=<token for the repositories you want agents to work on>
LMER_PUSH_ALLOW_LIST=gitlab.com/<your-group>   # where agents may push branches
EOF
```

Agents push only to repositories on `LMER_PUSH_ALLOW_LIST` (comma-separated:
a repo, a group prefix or a whole host). A `develop` run on a repository
outside the list is refused when it starts. With no list set, the run starts
but `gate-push` refuses its push.

For GitHub targets, set `GH_TOKEN` instead of `GITLAB_TOKEN`, and add
`LMER_ADDONS=forges` to `~/.lmer/.env`: GitHub PR work goes through the `gh`
CLI, which ships only in the `forges` addon. GitLab MRs need no addon. SSH
URLs work too: lmer prints what to forward when no key is set up. Tokens per host, and every
other variable, are covered in [AUTHENTICATION.md](docs/AUTHENTICATION.md) and
[LMER-CLI.md](docs/LMER-CLI.md).

**Rather not set up a hosted repo?** The work repo can instead be a local bare
repository that the platform serves to sessions. Once lmer is installed (step
2), run `lmer work-repo init` and set `LMER_WORK_REPO=~/.lmer/work.git` (no
token) in place of the first two lines above. It works on this machine only,
needs the platform running, and shows no web links. Moving it to a hosted
remote later is a `git push --mirror`. See
[LOCAL-WORK-REPO.md](docs/LOCAL-WORK-REPO.md).

### 2. Install and start the platform

```bash
uv tool install lmer
lmer platform run           # starts the daemon and Ratchet
```

Open <http://127.0.0.1:8600>. Log in with any username; the password is
printed by `lmer platform secret`. The session image is pulled from
`ghcr.io/lmer2/lmer` on first use. The package carries the web UI, so you need
no clone and no Node.

To update later: `uv tool upgrade lmer`, then restart `lmer platform run`.
Until you restart, the UI shows a banner asking for it.

**From a checkout (development):** `uv tool install --force --from . lmer`
in the clone, then `lmer platform setup-ui` to build the web UI from `web/`,
and `lmer platform run`. Repeat the install and `setup-ui` after each
`git pull`.

More: [PLATFORM-QUICKSTART.md](docs/PLATFORM-QUICKSTART.md) covers remote
access behind a reverse proxy, settings, digests and uploads.
[PLATFORM-CONTAINER.md](docs/PLATFORM-CONTAINER.md) covers running the platform
itself as a container.

### 3. Say hello to Ratchet

Click Ratchet's face in the app bar to open its chat, and tell it what you want.
That's the whole interface: you don't start runs yourself.

![Ratchet's chat drawer](docs/images/ratchet-chat.png)

## Working with Ratchet

Tell Ratchet what you want in plain words. It picks the task, starts and names
the runs, watches them, brings their questions to you and reports back. Ask it
*"what's waiting on me?"* at any time.

### From issue to a mergeable MR: the everyday loop

The most common flow, in one request:

> start a develop run on northpeak/checkout-api#42 and drive it through review
> until the MR is mergeable

What Ratchet does with it:

1. **Develop.** It starts a `develop` run on the issue. The agent reads the
   issue, asks you anything it can't decide, branches, makes the change, runs
   the tests and linters, pushes and opens the MR.
2. **Review.** When the MR is up, Ratchet starts a `review` run on it. The
   reviewer reads the diff and posts its findings as inline comments.
3. **Follow up.** Ratchet sends the developer a `/followup`. The developer
   fixes the findings (or answers them), pushes and replies in the threads.
4. **Re-review.** Ratchet turns the reviewer again with its own `/followup`.
   Steps 3 and 4 repeat until the reviewer has nothing left.
5. **Mergeable.** Once every point is settled, Ratchet tells you the MR is
   ready and adds a merge task to its list. Merging stays with you.

Ratchet keeps the loop moving: when one side has finished and the other hasn't
been told, it takes that turn. Questions from either run come to you through
Ratchet, or answer them on the run itself:

![A run waiting on a question](docs/images/run-detail.png)

This loop needs `develop` and `review` taskdefs (see
[Teach it your workflows](#teach-it-your-workflows)). With only the built-in
`chat`, ask for the steps one at a time, e.g. *"work #42 to an MR"*, then
*"review that MR"*.

### Review a merge request

> review MR 57 in checkout-api and post your comments on it

The agent reads the diff and the existing threads and posts inline comments,
using the `gitlab-review` / `github-review` tools in its container. GitHub PRs
work the same way once the `forges` addon is enabled (`LMER_ADDONS=forges`, see
[Create a work repo](#1-create-a-work-repo)); GitLab MRs need no addon.

### Hand it a batch

> here are this week's bugs: checkout-api #42 and #51, billing-service #7. Work
> each one and tell me what needs me.

Ratchet starts one run per item, within the platform's worker limit. The fleet view shows them all, runs waiting on you first.
Ratchet hears when a run stops or goes quiet and tells you which ones need a
decision. To split work by team, use projects: each gets its own Ratchet and
colour, and can be mapped to a Slack channel or Matrix room
([PROJECTS.md](docs/PROJECTS.md)).

### Talk to it from Slack or Matrix

> **@lmer** fix the checkout session timeout in northpeak/checkout-api, issue 42

Ratchet answers in the thread and connects the runs it starts to it, so their
progress and questions arrive there and you reply there. Setup takes a bot
token and an allow-list of people who may talk to it, in `~/.lmer/.env`:

```bash
LMER_ASSISTANT_MENTION_ROUTING=true
SLACK_BOT_TOKEN=xoxb-...
SLACK_APP_TOKEN=xapp-...
LMER_SLACK_DM_ALLOWED_USERS=<your Slack member id>
```

Then restart `lmer platform run`. The required Slack app scopes and the Matrix
equivalent are in
[PLATFORM-QUICKSTART.md](docs/PLATFORM-QUICKSTART.md#assistant-mentions-and-dm-replies),
and the routing rules are in [ASSISTANT-MENTIONS.md](docs/ASSISTANT-MENTIONS.md).

### Tell it how you work, once

Standing instructions (Project settings → Standing instructions) are read by
the project's Ratchet every time it starts, for example *"use the develop task for issues"* or *"never start
more than three runs on billing-service"*.

## Teach it your workflows

A *taskdef* is a task's instructions: what an agent does with an issue, an MR,
or anything else. lmer ships `chat`, which handles one-off requests. The review
loop above needs two of your own, `develop` and `review`. Here is how to set
them up.

A taskdef is a directory with an `instructions.txt`, which the agent reads when
it starts, and optionally a `followup.txt`, which it reads each time it gets a
`/followup`. Both are plain text with `{{ LMER_* }}` variables filled in. Put
them in your work repo so every run (and your team) sees them:

```text
lmer-work/                      # your work repo
└── taskdef/
    ├── develop/
    │   ├── instructions.txt
    │   └── followup.txt
    └── review/
        ├── instructions.txt
        └── followup.txt
```

A sketch of each file. Write yours in your team's words; the agent follows
them literally.

`develop/instructions.txt`:

```text
Work {{ LMER_TASK_TARGET }} to a merge request.
1. Read the issue. If anything is unclear, ask with `lmer-signal ask` before coding.
2. Create a branch. Make the change, with tests.
3. Run `gate-check`, commit with `gate-commit`, push with `gate-push`.
4. Open the MR, then report it with `lmer-signal "MR opened: <url>"`.
```

`develop/followup.txt`:

```text
The MR has review comments. Read every open thread.
Fix what is right, reply with your reasoning where you disagree.
Commit and push with the gate commands, reply in each thread, then signal that you are done.
```

`review/instructions.txt`:

```text
Review the merge request {{ LMER_TASK_TARGET }}.
Read the diff and the existing threads with `gitlab-review` (or `github-review`).
Post each finding as an inline comment and mark which ones block a merge.
If nothing blocks, say the MR is ready to merge. Signal when the review is posted.
```

`review/followup.txt`:

```text
The developer pushed fixes. Check each of your open threads against the new commits.
Resolve the ones that are fixed and reply on the ones that aren't.
Say whether anything still blocks the merge, then signal.
```

Commit and push them to the work repo; new runs pick them up. (A work repo
migrated to the schema form keeps them in `_taskdef/` instead; see
[SCHEMA.md](docs/SCHEMA.md).) Ratchet can now
start `develop` and `review` runs, and its `/followup` turns land in the
`followup.txt` steps.

For a personal taskdef that you don't want to share, use a local directory
instead: `echo "LMER_TASKDEF_PATHS=$HOME/my-tasks" >> ~/.lmer/.env` (an
absolute path, since `~` is not expanded). A taskdef for one project only goes
in the work repo's `<host>/<project>/taskdef/`. Built in are `chat`,
`orchestrate` (Ratchet) and `release`. Templates, variables and shared
snippets: [TASKDEFS.md](docs/TASKDEFS.md).

## Starting runs yourself

You rarely need this; it is for scripting, debugging, or using lmer without the
platform.

**From the platform:** the `run` button opens a form for the task, target and
options.

![The run form](docs/images/spawn-run.png)

**From a script:** `lmer-ctl` is the control CLI Ratchet itself uses. It needs
the platform's address and secret:

```bash
export LMER_PLATFORM_URL=http://127.0.0.1:8600
export LMER_PLATFORM_SECRET="$(lmer platform secret)"
lmer-ctl spawn develop https://gitlab.com/northpeak/checkout-api/-/issues/42 --title "Checkout session timeout"
```

**Without the platform:** `lmer` starts one session in your terminal. Install
it from PyPI. It needs the same `~/.lmer/.env` setup as the platform (see
[Create a work repo](#1-create-a-work-repo)).

```bash
uv tool install lmer      # upgrade with: uv tool upgrade lmer

lmer chat https://gitlab.com/northpeak/checkout-api/-/issues/42   # an issue, MR or PR (also /-/work_items/<id>)
lmer develop https://gitlab.com/northpeak/checkout-api/-/issues/42 # with your develop taskdef
lmer chat https://gitlab.com/group/project.git                    # a repository
lmer chat /path/to/checkout                                       # a local clone (uses its remote)
cd /path/to/checkout && lmer chat                                 # the current directory
lmer chat https://gitlab.com/group/project.git --branch feature/x # a specific branch
lmer chat https://gitlab.com/group/project.git --exec -- bash     # a shell in the container instead
lmer chat <target> --harness codex                                # another agent (or LMER_HARNESS)
```

The full CLI reference is [LMER-CLI.md](docs/LMER-CLI.md). Harness setup and
the capability matrix are in [HARNESSES.md](docs/HARNESSES.md); other harnesses
can be added without forking lmer.

### API key instead of a subscription

Put the key in `~/.lmer/.env`; lmer forwards API keys and other variables
there into the container:

```bash
ANTHROPIC_API_KEY=<your key>
```

See [AUTHENTICATION.md](docs/AUTHENTICATION.md) for the full reference.

## Coming from herdr?

[herdr](https://github.com/herdrdev/herdr) calls itself "the runtime your
coding agents live on": agents run in terminal panes on your machine or on
servers you reach over SSH. lmer takes the same "many agents at once" idea and
puts each agent in its own container behind a web control plane.

| You know this from herdr | In lmer |
|---|---|
| An agent in a terminal pane on your machine | An agent in its own container. Your host stays clean, and two runs can't step on each other's checkout |
| Background server, detach and reattach | Sessions keep running in their containers. Reattach from the web terminal, or with `lmer follow <container>` |
| Panes marked working, blocked or idle | The fleet view shows each run's state, attention first. A run waiting on you shows a reply box |
| Attaching to it from another machine | A web app: one platform runs one host's containers, and you open it from any browser, phone included (see [reaching it from another machine](docs/PLATFORM-QUICKSTART.md#reaching-it-from-another-machine)) |
| Agents driving each other through the socket API | Ratchet starts and steers runs. Agents reach you with `lmer-signal`, and a run can fan work out to helper agents (`--agents`) |
| Starting agents from your terminal or a script | Ask Ratchet in the web chat, Slack or Matrix; `lmer-ctl` for scripts |

What lmer is built around beyond that: the work repo (run state that lives in
git and outlives the container), house rules with commit gates, and
issue/MR-shaped tasks.

## Learn more

- [How lmer works](docs/HOW-LMER-WORKS.md): a one-page tour with diagrams. Start here.
- [Documentation index](docs/INDEX.md): every doc, by topic.
- [Container](docs/CONTAINER.md): the session image, mounts, FIPS and the Podman runtime.
- [Working on lmer itself](docs/DEVELOPMENT.md#working-on-lmer-itself): dev setup and conventions.
- [Release flow](docs/RELEASE-FLOW.md): how lmer is released to PyPI.

lmer is developed on GitLab and mirrored read-only to
[github.com/lmer2/lmer](https://github.com/lmer2/lmer). GitLab has the most
polished integration; GitHub works, with some rough edges still being smoothed
out.

lmer is Apache-2.0. The package also carries the platform's web UI, built from
third-party npm packages under their own licences; each is listed, with its
licence text, in `THIRD-PARTY-LICENSES.txt` beside the UI in the installed
package (`lmer_resources/ui/`).
