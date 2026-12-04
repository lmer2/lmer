# CI: runners, image builds and rehearsals

How this repository's GitLab pipeline (`.gitlab-ci.yml`) is set up: which runner
each job uses, how container images are built and published, how to rehearse a
release of the images, and which parts of the file must not change casually.

## Where jobs run

Every job except `pytest` runs on the **rootless runner**, chosen by the tag
`rootless`. Each job gets the tag through the hidden job `.rootless`, which it
`extends`. The tag is not put in `default:`, so an untagged job is a visible
omission, not a forgotten exception.

`pytest` stays untagged and keeps running on the shared Docker-in-Docker runner.
It needs up to three hours, and the rootless runner caps a job at 60 minutes.
It moves when the test-system redesign splits it into jobs that fit the cap.

`tests/test_ci_pipeline.py` resolves `extends` and fails if any job in any CI
file of the repository (`.gitlab-ci.yml`, and any YAML under `ci/` that defines
jobs) lacks the `rootless` tag, apart from a commented allow-list that holds
`pytest` only. A child pipeline inherits neither `default:` nor a hidden job
from the parent file, so it must carry the tag itself.

### What a rootless runner must provide

- A docker or podman executor whose jobs run unprivileged. No `/dev/fuse` is
  needed, and no Docker-in-Docker: nothing in this pipeline uses `services:`.
- Nested user namespaces allowed inside a job.
- A kernel that mounts overlay inside such a namespace.
- A real filesystem for image volumes (not overlay on overlay).
- Enough room for three builds at once inside the 60-minute cap. The session
  image is the largest; measured with three builds sharing the host and no
  cache, it took about 17 minutes.

## How images are built and published

There are four container targets across three recipes: the session image (`Containerfile` `--target base`), the minimal `core` platform runtime (`Containerfile` `--target core`), the `platform` OCI overlay addon (`Containerfile.addons` `--target platform`), and the Matrix bridge (`Dockerfile.matrix-bridge`).

**Build stage.** Each artifact is built once per pipeline with buildah, in the
pinned image `quay.io/buildah/stable:v<version>-immutable`, with
`buildah build --layers` (one layer per instruction, as docker builds them) and
`BUILDAH_FORMAT=docker` (a docker v2 manifest, as before). The job pushes the
commit-tagged image with `buildah push --digestfile`, and
`scripts/ci-image.sh digest` turns that file into a dotenv line
(`SESSION_IMAGE_DIGEST`, `CORE_IMAGE_DIGEST`, `PLATFORM_ADDON_DIGEST`, `MATRIX_BRIDGE_IMAGE_DIGEST`)
for the publish stage.

**Publish stage** (tag pipelines, and the next-release branch — see
[The next-release tag](#the-next-release-tag)). A publish job never builds. In
the pinned skopeo image it runs `scripts/ci-image.sh promote`, which for each
tag copies `<repo>@<digest>` to `<repo>:<tag>` with
`skopeo copy --preserve-digests`, then asks the registry what the tag resolves
to (`skopeo inspect`) and fails unless it is the built digest. Each tag logs one
line, `ci-image.sh: OK <repo>:<tag>  built=<digest>  published=<digest>`. That
line is how a release shows it published exactly what the build stage built
(#189; see also [RELEASE-FLOW.md](RELEASE-FLOW.md) step 7).

Each image job's body (tool image, settings, login, script) lives in a hidden
job: `.build-session-image`, `.build-core-image`, `.build-platform-addon`,
`.build-matrix-bridge-image`, `.promote-session-image`, `.promote-core-image`,
`.promote-platform-addon`, `.promote-matrix-bridge-image`. The real job extends it and sets only its stage,
rules, `dependencies:`, `environment:` and destination (`LMER_CI_IMAGE_REPO`
and `LMER_CI_IMAGE_TAG` for a build, `LMER_CI_PROMOTE_REPO` and
`LMER_CI_PROMOTE_TAGS` for a promotion).

The destination names carry the `LMER_CI_` prefix on purpose. A project, group
or instance CI/CD variable outranks a job variable written in this file, so a
generic name such as `IMAGE_REPO`, defined upstairs for some other project,
would silently redirect a build or a rehearsal into a real repository. A guard
test fails if a job sets one of the old bare names again.

## The next-release tag

Every push to the next-release branch (today `prep-release`; a merge is a push)
runs a pipeline of eight jobs: the four build jobs, then
`promote-next-release-container`, `promote-next-release-core-container`,
`promote-next-release-platform-addon` and
`promote-next-release-matrix-bridge-container`. Each promote job copies its
build job's digest to the moving tag (`next-release-core` for `core`, and
`next-release` for the session image, `platform` addon, and Matrix bridge) with
`scripts/ci-image.sh promote`, exactly as a release publishes `latest`, and logs
one `ci-image.sh: OK <repo>:<tag>  built=<digest>  published=<digest>`
line. A host pulls the `next-release` (`next-release-core` for `core`) tags to run what is about to be released.

- **Never a release tag.** The promote jobs write `next-release` only, never
  `latest` or `<tag>`, and record their deployments in the `next-release`
  environment, so `container-registry` still lists releases only. The Matrix
  bridge has no release tag at all; `next-release` is its only moving tag.
- **No tests in that pipeline.** pytest and pre-commit ran on the merge request
  before the merge; this pipeline only builds and promotes. A commit pushed to
  the branch directly, not through a merge request, is published untested.
  While a merge request *from* the branch is open (the release merge request),
  each push also starts that merge request's own pipeline beside this one.
- **The version these images report.** The rule sets `LMER_CI_STAMP_COMMIT` to
  the commit. Each build body turns it into a label with
  `scripts/ci-image.sh local-version` — `g` and the first **seven** hex digits —
  and passes that as the `LMER_LOCAL_VERSION` build argument. Each recipe runs
  `scripts/stamp-version.sh` on its copy of `pyproject.toml` before installing,
  then checks the installed version. So the platform footer and the package
  metadata (`pip show lmer`, `importlib.metadata.version("lmer")`) report
  `<release>+g<sha7>`, e.g. `0.14.0+g1a2b3c4`. The `g` keeps the label from
  ever being all digits, which Python's version normalisation would rewrite
  (`+0123456` reads back as `+123456`). Every other build passes an empty
  argument and installs the version `pyproject.toml` names. All three images
  also bake the full commit into `BUILD_INFO`.
- **Which session image a next-release `lmer` uses.** `+` is not legal in an
  image tag, so an installed `lmer` reporting `<release>+g<sha7>` resolves the
  session image `lmer:<sha7>`, from `LMER_REGISTRY` (default GHCR). Only the
  GitLab registry carries that tag: on a stamped build `build-container` also
  pushes `${CI_REGISTRY_IMAGE}:<sha7>` beside its usual eight-character
  `:${CI_COMMIT_SHORT_SHA}`, checking that the second push stored the same
  digest. Only stamped builds get the extra tag, so `:<sha7>` on the GitLab
  registry always names a next-release (or rehearsal) build. **A next-release
  host must therefore set `LMER_REGISTRY` to this project's GitLab registry**
  (`${CI_REGISTRY_IMAGE}`, the repository `build-container` pushes to);
  `lmer platform --container` forwards it into the platform container.
  `lmer platform --container --release-channel next-release` is the switch
  that runs next-release: it reads the commit from `next-release-core`'s
  `io.lmer.local-version` label and pins core, the `platform` addon
  (`${CI_REGISTRY_IMAGE}/addons/platform:<sha7>`) and the sessions to it, and
  refuses to start without `LMER_REGISTRY`
  ([PLATFORM-CONTAINER.md](PLATFORM-CONTAINER.md#running-next-release)). It
  relies on the `addons/platform:<sha7>` tag `build-platform-addon` pushes and
  the session `:<sha7>` tag `build-container` pushes; core it pulls as
  `next-release-core` and tags locally. Left at the GHCR default, starting a session fails to pull
  `lmer:<sha7>`:
  the GitHub workflow (`.github/workflows/container.yml`) would build
  prep-release, but the GitHub mirror does not receive the prep-release branch,
  so GHCR has no prep-release session images.
- **Pushes only.** A pipeline started by hand on the branch matches none of these
  jobs: it is a rehearsal's (below), and a rehearsal must not move
  `next-release`. To republish, retry the newest pipeline's promote job.
- **The tag follows the newest pipeline, unless a job is retried by hand.** A
  newer push cancels the older pipeline's builds (auto-cancel, below), and a
  promotion already running finishes long before the newer builds do, so the
  tag cannot move backwards on its own. Retrying an *older* pipeline's promote
  job, or its cancelled build jobs (which then run its promotes), does move it
  back to that commit: retry the newest pipeline's jobs instead.

**Renaming the branch.** The branch is named once, in the hidden job
`.next-release-branch`, whose single rule is a YAML anchor
(`&next-release-branch`) that every next-release job's `rules:` references.
Renaming it is a change to that one `if:` line. It is not in the top-level
`variables:` because that block is under the gate's baseline pin (below). A
test fails if the name appears anywhere else in the file.

The first real exercise of the rule is the first push to the branch after the
change merges: check that all eight jobs ran and each promote logged its `OK` line.

### The buildah storage.conf workaround

`ci/buildah/storage.conf` exists because of an upstream regression: since
buildah 1.44 the buildah image's own storage configuration names
fuse-overlayfs as `mount_program`, and a runner without `/dev/fuse` fails
before building anything
([buildah issue 6910](https://github.com/podman-container-tools/buildah/issues/6910)).
The file leaves `mount_program` out, so buildah uses the kernel's overlay.
`mount_program` must never be added back; a test fails if it is.

The file says `driver = "vfs"` and the job's `STORAGE_DRIVER=overlay` overrides
it. That pairing is the one measured on the runner; keep it.

**When it can go:** once a buildah release fixes that issue and its image
builds on the runner without the file. Then move the buildah pin to that
release, remove `CONTAINERS_STORAGE_CONF` from `.buildah` and delete the file,
and run a rehearsal.

### Moving the buildah or skopeo pin

Both tool images are pinned to a version tag in one place each, the hidden jobs
`.buildah` and `.skopeo`, and never to `latest`: the regression above reached
everyone through `latest`. To move a pin, change the tag there, then run a
rehearsal on the merge request's branch and link it in the merge request. A
test fails if either image is not pinned to a version.

### If the session build nears the cap

Every build starts cold: nothing is cached between pipelines. If the session
image's build grows toward the 60-minute cap, a registry layer cache
(`buildah build --cache-from/--cache-to` against a cache repository) is the
remedy. It is not set up today.

### Fallback: kaniko

kaniko also builds on the rootless runner. It is the fallback if buildah stops
working there, though its upstream is archived and a fork ships security
patches only.

## Rehearsing a release of the images

A tag pipeline cannot be re-run cheaply: this repository never re-points a tag,
so a publish job that fails on a release costs a version. The rehearsal jobs
run the same hidden bodies as the real image jobs against scratch destinations,
so the build-and-promote path can be exercised before a change merges.

**Rule:** when a change touches a tool pin, `ci/buildah/`, an image job,
`scripts/ci-image.sh` or `scripts/stamp-version.sh`, run a rehearsal on its branch and link the pipeline in
the merge request. This is a habit, not a gate: nothing forces it, and a
merge-request pipeline still does not run the session build, a push or a
promotion.

**How to start one.** In the project's *Build → Pipelines → Run pipeline* (or
the pipelines API), pick the feature branch and set the variable
`LMER_CI_IMAGE_REHEARSAL` to `true` (`1`, `true` or `yes`, any case). The
rehearsal jobs exist only when all of these hold:

- the pipeline was started by hand (web or API);
- `LMER_CI_IMAGE_REHEARSAL` is true;
- the ref is a branch, and not the default branch.

On a tag or the default branch they are never in the pipeline, whatever the
variable says. No real job's rule matches such a pipeline (the next-release
jobs run on pushes only), so it holds the eight `rehearse-*` jobs and nothing
else: no `pytest`, no `publish-pypi`, no `next-release` promotion.

**What it writes.** Only under `${CI_REGISTRY_IMAGE}/rehearsal/` (repositories
`session`, `core`, `platform-addon`, `matrix-bridge`): the build jobs push
`:<short sha>` (`:<short sha>-core` for `core`), and the publish jobs promote to
`rehearsal-<short sha>` and `rehearsal-latest` (`-core` suffixed for `core`). No deployment is recorded. Nothing cleans that path up
automatically. The rehearsal builds set `LMER_CI_STAMP_COMMIT`, so they also
exercise the next-release version stamp: each build log shows a
`stamp-version.sh: … -> <release>+g<sha7>` line and the installed-version
check after it, and `rehearse-build-container` / `rehearse-build-core-container`
/ `rehearse-build-platform-addon` push the extra seven-character sha tag (`:<sha7>`
/ `:<sha7>-core`) with their `OK … digest=` line. The empty-label path, which
every other build takes, is then
first exercised by the default-branch pipeline after the merge — still before
any release tag.

**How to read the result.** All eight jobs green. In each of
`rehearse-build-*`, the job duration against the 60-minute cap. In each
`rehearse-publish-*`, one
`ci-image.sh: OK … built=<digest> published=<digest>` line per tag, with the
two digests equal.

Run one rehearsal at a time on a branch: a second one for a newer commit
cancels the first one's build jobs (see auto-cancel below).

## Cancelling superseded pipelines (auto-cancel)

`default:` sets `interruptible: true`, and `workflow:` sets
`auto_cancel: on_new_commit: interruptible`. When a new commit starts a
pipeline on a ref, GitLab cancels the running and waiting interruptible jobs of
the older pipelines on that ref. The publish jobs (`publish-pypi`,
`publish-container`, `publish-core-container`, `publish-platform-addon`, the four
`promote-next-release-*` jobs and the four rehearsal publish jobs) say
`interruptible: false`: a promotion must not stop halfway.

- **Merge requests:** a push to the merge request stops the previous
  pipeline's jobs, `pytest` included. This is what it is for.
- **Default branch:** the same, so a second push while the first pipeline
  runs stops that pipeline's `pytest` and image builds.
- **Next-release branch:** the same: a second push stops the first pipeline's
  image builds, so `next-release` skips to the newer commit.
- **Tags:** nothing; a tag never gets a new commit.
- **Rehearsals:** a push to a feature branch does not cancel a running
  rehearsal, because no job runs on a plain push to a feature branch. A job
  added later with such a rule would make every push cancel a running
  rehearsal's builds — which is already true of the next-release branch: a push
  there cancels a rehearsal running on it. A second rehearsal for a newer
  commit does cancel the first one's builds.

**What it leaves running.** The publish jobs, and a second pipeline for the
same commit: GitLab's auto-cancel only cancels pipelines for an older commit,
so a retargeted merge request, or a pipeline re-run, that starts a duplicate
for the same commit leaves the first one running. Cancel that one by hand.

**When it applies.** GitLab reads the setting and the `interruptible` flags
from the older pipeline, so only a pipeline whose own commit already contains
these settings can be cancelled.

**It depends on a project setting:** *Settings → CI/CD → General pipelines →
Auto-cancel redundant pipelines* must be on (it is by default). If an older
pipeline kept running although a newer commit's pipeline started, check that
first.

A pipeline shown as **canceled** with a newer pipeline on the same ref was
superseded, not failed.

## The gate's baseline pins

`gate-check --baseline` can reuse passing CI jobs instead of running the suite
locally ([GATE-CI-BASELINE.md](GATE-CI-BASELINE.md)). It holds each reused job
to a pin of its definition, and a pin also covers the top-level `variables:`,
`default:` and `workflow:` blocks. A change to any of those, or to the
`pytest` entry, moves the pin, and the baseline falls back to the full local
gate until someone re-audits the change and re-pins with
`gate-check --baseline --print-pins`.

So keep tool pins, build settings and anything job-specific in hidden jobs, and
change the top-level blocks or the `pytest` entry only on purpose.
`tests/test_ci_pipeline.py` holds a digest of the `pytest` entry and of
`variables:` and fails when either moves; update it together with the re-pin.
