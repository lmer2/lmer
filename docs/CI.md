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

There are three images: the session image (`Containerfile`), the platform
image (`Dockerfile.platform`) and the Matrix bridge (`Dockerfile.matrix-bridge`).

**Build stage.** Each image is built once per pipeline with buildah, in the
pinned image `quay.io/buildah/stable:v<version>-immutable`, with
`buildah build --layers` (one layer per instruction, as docker builds them) and
`BUILDAH_FORMAT=docker` (a docker v2 manifest, as before). The job pushes the
commit-tagged image with `buildah push --digestfile`, and
`scripts/ci-image.sh digest` turns that file into a dotenv line
(`SESSION_IMAGE_DIGEST`, `PLATFORM_IMAGE_DIGEST`) for the publish stage.

**Publish stage** (tag pipelines only). The publish job never builds. In the
pinned skopeo image it runs `scripts/ci-image.sh promote`, which for each
release tag copies `<repo>@<digest>` to `<repo>:<tag>` with
`skopeo copy --preserve-digests`, then asks the registry what the tag resolves
to (`skopeo inspect`) and fails unless it is the built digest. Each tag logs one
line, `ci-image.sh: OK <repo>:<tag>  built=<digest>  published=<digest>`. That
line is how a release shows it published exactly what the build stage built
(#189; see also [RELEASE-FLOW.md](RELEASE-FLOW.md) step 7).

Each image job's body (tool image, settings, login, script) lives in a hidden
job: `.build-session-image`, `.build-platform-image`,
`.build-matrix-bridge-image`, `.promote-session-image`,
`.promote-platform-image`. The real job extends it and sets only its stage,
rules, `dependencies:`, `environment:` and destination (`LMER_CI_IMAGE_REPO`
and `LMER_CI_IMAGE_TAG` for a build, `LMER_CI_PROMOTE_REPO` and
`LMER_CI_PROMOTE_TAGS` for a promotion).

The destination names carry the `LMER_CI_` prefix on purpose. A project, group
or instance CI/CD variable outranks a job variable written in this file, so a
generic name such as `IMAGE_REPO`, defined upstairs for some other project,
would silently redirect a build or a rehearsal into a real repository. A guard
test fails if a job sets one of the old bare names again.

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

**Rule:** when a change touches a tool pin, `ci/buildah/`, an image job or
`scripts/ci-image.sh`, run a rehearsal on its branch and link the pipeline in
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
variable says. No real job's rule matches such a pipeline, so it holds the five
`rehearse-*` jobs and nothing else: no `pytest`, no `publish-pypi`.

**What it writes.** Only under `${CI_REGISTRY_IMAGE}/rehearsal/` (repositories
`session`, `platform`, `matrix-bridge`): the build jobs push
`:<short sha>`, and the publish jobs promote to `rehearsal-<short sha>` and
`rehearsal-latest`. No deployment is recorded. Nothing cleans that path up
automatically.

**How to read the result.** All five jobs green. In each of
`rehearse-build-*`, the job duration against the 60-minute cap. In
`rehearse-publish-container` and `rehearse-publish-platform-container`, one
`ci-image.sh: OK … built=<digest> published=<digest>` line per tag, with the
two digests equal.

Run one rehearsal at a time on a branch: a second one for a newer commit
cancels the first one's build jobs (see auto-cancel below).

## Cancelling superseded pipelines (auto-cancel)

`default:` sets `interruptible: true`, and `workflow:` sets
`auto_cancel: on_new_commit: interruptible`. When a new commit starts a
pipeline on a ref, GitLab cancels the running and waiting interruptible jobs of
the older pipelines on that ref. The publish jobs (`publish-pypi`,
`publish-container`, `publish-platform-container` and the two rehearsal publish
jobs) say `interruptible: false`: a release must not stop halfway.

- **Merge requests:** a push to the merge request stops the previous
  pipeline's jobs, `pytest` included. This is what it is for.
- **Default branch:** the same, so a second push while the first pipeline
  runs stops that pipeline's `pytest` and image builds.
- **Tags:** nothing; a tag never gets a new commit.
- **Rehearsals:** a push to the branch does not cancel a running rehearsal,
  because no job runs on a plain push to a feature branch. A job added later
  with such a rule would make every push cancel a running rehearsal's builds.
  A second rehearsal for a newer commit does cancel the first one's builds.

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
