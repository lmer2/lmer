"""The tag pipeline publishes the image the build stage verified (#189).

Two kinds of test here, because the property has two halves.

``scripts/ci-image.sh`` is exercised for real against a stubbed ``skopeo`` and
real digest files: it is the piece that decides what gets published, and its
interesting behaviour is the refusals — an image that was never pushed, a digest
that arrived empty because the dotenv did not propagate, a published manifest
that came back different from the built one. Those paths never run in a green
pipeline, so a green pipeline is no evidence about them.

The rest are guards over ``.gitlab-ci.yml``. They pin the shape the fix depends
on — the publish jobs build nothing, each image is built once, and the variable
the publish job reads is the one the build job writes — because the regression
they guard against is invisible: a build restored to a publish job produces a
perfectly green pipeline that publishes an unverified artifact, which is exactly
how #189 shipped in the first place.
"""

import json
import os
import re
import shutil
import subprocess
import tempfile
import textwrap
from pathlib import Path

import pytest
import yaml

REPO_ROOT = Path(__file__).parent.parent
CI_FILE = REPO_ROOT / ".gitlab-ci.yml"
CI_IMAGE_SH = REPO_ROOT / "scripts" / "ci-image.sh"

REPO = "registry.example.com/group/proj"
DIGEST_A = "sha256:" + "a1" * 32
DIGEST_B = "sha256:" + "b2" * 32


# --- running scripts/ci-image.sh against a stubbed skopeo ---------------------

# Records each call as one JSON array, so a test compares exact argument lists
# rather than a space-joined rendering that would hide quoting mistakes. An
# `inspect` answers with the digest STUB_INSPECT maps the reference's tag to.
SKOPEO_STUB = textwrap.dedent(
    """\
    #!/usr/bin/env python3
    import json, os, sys

    args = sys.argv[1:]
    with open(os.environ["STUB_LOG"], "a") as fh:
        fh.write(json.dumps(args) + "\\n")

    if args and args[0] == "inspect":
        tag = args[-1].rsplit(":", 1)[-1]
        answers = json.loads(os.environ.get("STUB_INSPECT", "{}"))
        if tag not in answers:
            sys.stderr.write("stub: no inspect answer for " + args[-1] + "\\n")
            sys.exit(1)
        sys.stdout.write(answers[tag] + "\\n")
    """
)


@pytest.fixture
def skopeo():
    """A ``skopeo`` on PATH that records its arguments and answers ``inspect``.

    ``run(*args, inspect={tag: digest})`` runs the script; ``calls`` is every
    skopeo invocation so far, each as its argument list; ``digest_file(text)``
    writes a file the way ``buildah push --digestfile`` would.
    """
    with tempfile.TemporaryDirectory() as tmp:
        tmpdir = Path(tmp)
        bindir = tmpdir / "bin"
        bindir.mkdir()
        stub = bindir / "skopeo"
        stub.write_text(SKOPEO_STUB, encoding="utf-8")
        stub.chmod(0o755)
        log = tmpdir / "calls.log"
        log.touch()

        class Skopeo:
            def run(self, *args, inspect=None):
                env = dict(os.environ)
                env["PATH"] = f"{bindir}{os.pathsep}{env['PATH']}"
                env["STUB_LOG"] = str(log)
                env["STUB_INSPECT"] = json.dumps(inspect or {})
                return subprocess.run(
                    ["sh", str(CI_IMAGE_SH), *args],
                    capture_output=True,
                    text=True,
                    env=env,
                    cwd=REPO_ROOT,
                )

            def digest_file(self, text):
                path = tmpdir / "image.digest"
                path.write_text(text, encoding="utf-8")
                return str(path)

            @property
            def missing_file(self):
                return str(tmpdir / "never-written.digest")

            @property
            def calls(self):
                return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]

        yield Skopeo()


def expected_calls(digest, *tags):
    """The exact sequence ``promote`` must issue: per tag, the copy then its re-read."""
    calls = []
    for tag in tags:
        calls.append(["copy", "--preserve-digests", f"docker://{REPO}@{digest}", f"docker://{REPO}:{tag}"])
        calls.append(["inspect", "--no-tags", "--format", "{{.Digest}}", f"docker://{REPO}:{tag}"])
    return calls


@pytest.mark.parametrize(
    "content",
    [pytest.param(DIGEST_A, id="no-trailing-newline"), pytest.param(DIGEST_A + "\n", id="trailing-newline")],
)
def test_digest_reports_the_pushed_digest_as_a_dotenv_line(skopeo, content):
    """The build job's whole output: one ``VAR=sha256:…`` line for the publish job."""
    result = skopeo.run("digest", skopeo.digest_file(content), "SESSION_IMAGE_DIGEST")
    assert result.returncode == 0, result.stderr
    assert result.stdout == f"SESSION_IMAGE_DIGEST={DIGEST_A}\n"
    assert skopeo.calls == []


def test_digest_refuses_a_missing_digest_file(skopeo):
    """No digest file means the push never happened or never finished.

    Reporting nothing here would hand the publish job an empty digest, which is
    the failure the format check downstream exists to catch — but it is cheaper
    and clearer to fail in the job that actually knows the push did not happen.
    """
    result = skopeo.run("digest", skopeo.missing_file, "SESSION_IMAGE_DIGEST")
    assert result.returncode != 0
    assert "missing" in result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize(
    "content",
    [
        pytest.param("", id="empty"),
        pytest.param("\n", id="only-a-newline"),
        pytest.param("sha256:abc\n", id="too-short"),
        pytest.param("sha256:" + "z" * 64, id="not-hex"),
        pytest.param(f"{DIGEST_A}\n{DIGEST_B}\n", id="two-digests"),
        pytest.param(f" {DIGEST_A}", id="leading-space"),
        pytest.param(f"{REPO}@{DIGEST_A}", id="a-reference-not-a-digest"),
    ],
)
def test_digest_refuses_a_file_that_is_not_exactly_one_digest(skopeo, content):
    result = skopeo.run("digest", skopeo.digest_file(content), "SESSION_IMAGE_DIGEST")
    assert result.returncode != 0
    assert result.stdout == ""
    assert "digest file" in result.stderr


def test_promote_copies_the_built_digest_to_every_release_tag_and_re_reads_each(skopeo):
    """The fix itself: copy by digest, then ask the registry — never build.

    The exact sequence, so a script that copies every tag first and checks only
    one, or forgets ``--preserve-digests`` or ``--no-tags``, fails here.
    """
    result = skopeo.run(
        "promote", REPO, DIGEST_A, "v1.2.3", "latest",
        inspect={"v1.2.3": DIGEST_A, "latest": DIGEST_A},
    )
    assert result.returncode == 0, result.stderr
    assert skopeo.calls == expected_calls(DIGEST_A, "v1.2.3", "latest")


def test_promote_logs_both_digests_side_by_side_on_one_line(skopeo):
    """#189 asks for the comparison to be demonstrated, not assumed.

    On one line, because the job log is where this record survives — a built
    digest on one line and a published one forty lines later is a thing a reader
    has to reassemble before they can see whether it held.
    """
    result = skopeo.run("promote", REPO, DIGEST_A, "v1.2.3", "latest",
                        inspect={"v1.2.3": DIGEST_A, "latest": DIGEST_A})
    assert result.returncode == 0, result.stderr
    ok_lines = [line for line in result.stdout.splitlines() if line.startswith("ci-image.sh: OK ")]
    assert ok_lines == [
        f"ci-image.sh: OK {REPO}:v1.2.3  built={DIGEST_A}  published={DIGEST_A}",
        f"ci-image.sh: OK {REPO}:latest  built={DIGEST_A}  published={DIGEST_A}",
    ]


def test_promote_is_idempotent_so_a_partial_failure_can_be_re_run(skopeo):
    """A publish job that dies between two tags has to be safe to re-run.

    A copy by digest to a tag is idempotent, so the re-run redoes the whole
    promotion rather than resuming into a half-tagged state. Asserted rather than
    reasoned about, because it is a property of the sequence and any future step
    that recorded state or skipped work "because it already ran" would break it
    silently.
    """
    inspect = {"v1.2.3": DIGEST_A, "latest": DIGEST_A}
    first = skopeo.run("promote", REPO, DIGEST_A, "v1.2.3", "latest", inspect=inspect)
    calls_after_first = list(skopeo.calls)
    second = skopeo.run("promote", REPO, DIGEST_A, "v1.2.3", "latest", inspect=inspect)

    assert first.returncode == 0, first.stderr
    assert second.returncode == 0, second.stderr
    assert first.stdout == second.stdout
    assert calls_after_first == expected_calls(DIGEST_A, "v1.2.3", "latest")
    assert skopeo.calls[len(calls_after_first):] == calls_after_first


@pytest.mark.parametrize(
    "inspect",
    [
        pytest.param({"v1.2.3": DIGEST_B, "latest": DIGEST_A}, id="first-tag"),
        pytest.param({"v1.2.3": DIGEST_A, "latest": DIGEST_B}, id="second-tag-only"),
    ],
)
def test_promote_fails_when_a_published_digest_is_not_the_built_one(skopeo, inspect):
    """The registry's answer after the copy is the evidence, for every tag.

    The second-tag case is the one a script that re-reads only the first tag
    would pass.
    """
    result = skopeo.run("promote", REPO, DIGEST_A, "v1.2.3", "latest", inspect=inspect)
    assert result.returncode != 0
    assert "FAIL" in result.stderr
    assert DIGEST_A in result.stderr and DIGEST_B in result.stderr


@pytest.mark.parametrize(
    "digest",
    [
        pytest.param("", id="empty-dotenv-did-not-propagate"),
        pytest.param("sha256:abc", id="too-short"),
        pytest.param("sha256:" + "z" * 64, id="not-hex"),
        pytest.param("latest", id="a-tag-not-a-digest"),
    ],
)
def test_promote_refuses_anything_that_is_not_a_digest_before_touching_the_registry(skopeo, digest):
    """An unset dotenv variable arrives as the empty string.

    ``docker://<repo>@`` would degrade to the bare repository, i.e. ``:latest``,
    and the job would cheerfully re-publish whatever ``latest`` already was.
    Refusing before any skopeo call is what keeps a lost variable from becoming
    a silent mis-publish.
    """
    result = skopeo.run("promote", REPO, digest, "v1.2.3", inspect={"v1.2.3": DIGEST_A})
    assert result.returncode != 0
    assert "is not a sha256 digest" in result.stderr
    assert skopeo.calls == []


@pytest.mark.parametrize(
    ("commit", "label"),
    [
        pytest.param("1a2b3c4d5e6f7a8b9c0d1a2b3c4d5e6f7a8b9c0d", "g1a2b3c4", id="full-sha"),
        pytest.param("0123456789abcdef0123456789abcdef01234567", "g0123456", id="leading-zero-digits"),
        pytest.param("1a2b3c4", "g1a2b3c4", id="exactly-seven"),
    ],
)
def test_local_version_is_g_and_the_first_seven_hex_digits(skopeo, commit, label):
    """Seven, the length the GHCR session tag and lmer's tag lookup use; `g`, so
    PEP 440 never reads the label as a number and drops a leading zero (#758)."""
    result = skopeo.run("local-version", commit)
    assert result.returncode == 0, result.stderr
    assert result.stdout == label + "\n"
    assert skopeo.calls == []


@pytest.mark.parametrize("args", [pytest.param([""], id="empty"), pytest.param([], id="absent")])
def test_local_version_is_empty_without_a_commit(skopeo, args):
    """Every build that is not a next-release build."""
    result = skopeo.run("local-version", *args)
    assert result.returncode == 0, result.stderr
    assert result.stdout == ""


@pytest.mark.parametrize(
    "commit",
    [
        pytest.param("1A2B3C4D5E", id="uppercase"),
        pytest.param("1a2b3c", id="too-short"),
        pytest.param("1a2b3c4 ", id="space"),
        pytest.param("next-release", id="not-hex"),
    ],
)
def test_local_version_refuses_anything_but_a_lowercase_hex_sha(skopeo, commit):
    result = skopeo.run("local-version", commit)
    assert result.returncode != 0
    assert result.stdout == ""


# --- structural guards over the CI configuration ------------------------------
#
# Every guard reads jobs with `extends` resolved, the way GitLab does, because
# the image jobs keep their body in hidden jobs: a guard that searched a job's
# own text for a string now living in its parent would pass vacuously.

CI_DIR = REPO_ROOT / "ci"
# Literal paths, so the gate's text-diff scan can classify them
# (tests/test_gate_text_diff_subset.py).
CONTAINERFILE = REPO_ROOT / "Containerfile"
ADDONS_CONTAINERFILE = REPO_ROOT / "Containerfile.addons"
MATRIX_BRIDGE_RECIPE = REPO_ROOT / "Dockerfile.matrix-bridge"
STORAGE_CONF = CI_DIR / "buildah" / "storage.conf"

# Top-level keys that are pipeline settings, not jobs.
GLOBAL_KEYWORDS = {
    "stages", "default", "variables", "workflow", "include",
    "image", "services", "cache", "before_script", "after_script",
}

# Jobs that may run without the rootless tag. pytest stays on the shared
# Docker-in-Docker runner until the test-system redesign gives it jobs that fit
# the rootless runner's 60-minute cap. Nothing else belongs here.
UNTAGGED_ALLOW_LIST = {"pytest"}

BUILDAH_IMAGE_REPO = "quay.io/buildah/stable"
SKOPEO_IMAGE_REPO = "quay.io/skopeo/stable"

# (recipe, target) -> the one real job that builds it
BUILDERS = {
    ("Containerfile", "base"): "build-container",
    ("Containerfile", "core"): "build-core-container",
    ("Containerfile.addons", "platform"): "build-platform-addon",
    ("Dockerfile.matrix-bridge", None): "build-matrix-bridge-container",
}
BUILD_JOBS = tuple(BUILDERS.values())

# publish job -> (build job it promotes from, the dotenv variable carrying the digest)
PROMOTION = {
    "publish-container": ("build-container", "SESSION_IMAGE_DIGEST"),
    "publish-core-container": ("build-core-container", "CORE_IMAGE_DIGEST"),
    "publish-platform-addon": ("build-platform-addon", "PLATFORM_ADDON_DIGEST"),
    "promote-next-release-container": ("build-container", "SESSION_IMAGE_DIGEST"),
    "promote-next-release-core-container": ("build-core-container", "CORE_IMAGE_DIGEST"),
    "promote-next-release-platform-addon": ("build-platform-addon", "PLATFORM_ADDON_DIGEST"),
    "promote-next-release-matrix-bridge-container": (
        "build-matrix-bridge-container", "MATRIX_BRIDGE_IMAGE_DIGEST",
    ),
}
PUBLISH_JOBS = tuple(PROMOTION)
# The release publishes write `<tag>` and `latest` (`-core` suffixed for core);
# the next-release promotes write the moving `next-release` tag(s) (#758).
RELEASE_PUBLISH_JOBS = ("publish-container", "publish-core-container", "publish-platform-addon")
NEXT_RELEASE_JOBS = tuple(job for job in PROMOTION if job.startswith("promote-next-release-"))
NEXT_RELEASE_TAG = "next-release"
EXPECTED_NEXT_RELEASE_TAGS = {
    "promote-next-release-container": "next-release",
    "promote-next-release-core-container": "next-release-core",
    "promote-next-release-platform-addon": "next-release",
    "promote-next-release-matrix-bridge-container": "next-release",
}
NEXT_RELEASE_RULE_JOB = ".next-release-branch"
LOCAL_VERSION_LINE = 'LMER_LOCAL_VERSION=$(scripts/ci-image.sh local-version "${LMER_CI_STAMP_COMMIT:-}")'
LOCAL_VERSION_ARG = '--build-arg "LMER_LOCAL_VERSION=${LMER_LOCAL_VERSION}"'

# A rehearsal job is named for its real twin and runs the same hidden body
# against a scratch destination (docs/CI.md).
REHEARSAL_PREFIX = "rehearse-"
REHEARSAL_VARIABLE = "LMER_CI_IMAGE_REHEARSAL"
REHEARSAL_PATH = "/rehearsal/"
REHEARSAL_JOBS = {
    "rehearse-build-container": "build-container",
    "rehearse-build-core-container": "build-core-container",
    "rehearse-build-platform-addon": "build-platform-addon",
    "rehearse-build-matrix-bridge-container": "build-matrix-bridge-container",
    "rehearse-publish-container": "publish-container",
    "rehearse-publish-core-container": "publish-core-container",
    "rehearse-publish-platform-addon": "publish-platform-addon",
    # The bridge has no release publish; its promotion body is the next-release one.
    "rehearse-publish-matrix-bridge-container": "promote-next-release-matrix-bridge-container",
}


def is_rehearsal(name):
    return name.startswith(REHEARSAL_PREFIX)


def deep_merge(base, override):
    """GitLab's `extends` merge: hashes merge key by key, anything else is replaced."""
    merged = dict(base)
    for key, value in override.items():
        if isinstance(value, dict) and isinstance(merged.get(key), dict):
            merged[key] = deep_merge(merged[key], value)
        else:
            merged[key] = value
    return merged


def resolve(config, name, _seen=()):
    """The job ``name`` with every ``extends`` applied, parents first.

    Later parents win over earlier ones and the job's own keys win over all of
    them, and the ``extends`` key itself is dropped, as GitLab does.
    """
    assert name not in _seen, f"extends cycle through {name}"
    definition = config[name]
    parents = definition.get("extends", [])
    if isinstance(parents, str):
        parents = [parents]
    resolved = {}
    for parent in parents:
        resolved = deep_merge(resolved, resolve(config, parent, _seen + (name,)))
    own = {key: value for key, value in definition.items() if key != "extends"}
    return deep_merge(resolved, own)


def job_names(config):
    return [
        name for name, definition in config.items()
        if name not in GLOBAL_KEYWORDS and not name.startswith(".") and isinstance(definition, dict)
    ]


def ci_files():
    """Every CI file of the repository: .gitlab-ci.yml and any YAML under ci/ defining jobs."""
    files = [CI_FILE]
    for path in sorted([*CI_DIR.rglob("*.yml"), *CI_DIR.rglob("*.yaml")]):
        if path.is_file():
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
            if isinstance(loaded, dict) and job_names(loaded):
                files.append(path)
    return files


def all_jobs():
    """(file, job name, resolved job) for every job in every CI file."""
    for path in ci_files():
        config = yaml.safe_load(path.read_text(encoding="utf-8"))
        for name in job_names(config):
            yield path, name, resolve(config, name)


def image_name(job):
    image = job.get("image")
    if isinstance(image, dict):
        return image.get("name")
    return image


def script_lines(job):
    """before_script and script as one list of lines, block scalars split."""
    lines = []
    for key in ("before_script", "script"):
        for entry in job.get(key, []) or []:
            lines.extend(str(entry).splitlines())
    return lines


def script_text(job):
    return "\n".join(script_lines(job))


def builds_in(job):
    """The `(recipe, target)` pairs a job builds, read from `buildah build`/`docker build`."""
    text = " ".join(script_text(job).split())
    recipes = []
    for command in ("buildah build", "buildah bud", "docker build"):
        for chunk in text.split(command)[1:]:
            words = chunk.split()
            if "-f" in words:
                recipe = words[words.index("-f") + 1]
                target = words[words.index("--target") + 1] if "--target" in words else None
                recipes.append((recipe, target))
    return recipes


@pytest.fixture(scope="module")
def pipeline():
    assert CI_FILE.is_file(), f"{CI_FILE} is missing"
    return yaml.safe_load(CI_FILE.read_text(encoding="utf-8"))


@pytest.fixture(scope="module")
def jobs(pipeline):
    """Every job in .gitlab-ci.yml, resolved."""
    return {name: resolve(pipeline, name) for name in job_names(pipeline)}


def test_the_extends_resolver_merges_the_way_gitlab_does():
    """The guards below are only as good as this helper, so it has its own test."""
    config = {
        ".a": {"variables": {"X": "a", "Y": "a"}, "script": ["a"], "tags": ["one"]},
        ".b": {"extends": ".a", "variables": {"Y": "b"}, "image": "b"},
        ".c": {"image": "c", "script": ["c"]},
        "job": {"extends": [".b", ".c"], "variables": {"Z": "job"}, "tags": ["two"]},
    }
    assert resolve(config, "job") == {
        "variables": {"X": "a", "Y": "b", "Z": "job"},
        "script": ["c"],
        "tags": ["two"],
        "image": "c",
    }


def test_every_job_runs_on_the_rootless_runner_except_the_allow_list():
    """A job added later cannot land on the Docker-in-Docker runner by omission.

    That includes a child pipeline under ci/, which inherits neither `default:`
    nor a hidden job from the parent file, so it has to carry the tag itself.
    """
    seen = set()
    for path, name, job in all_jobs():
        seen.add(name)
        tags = job.get("tags") or []
        if name in UNTAGGED_ALLOW_LIST:
            assert "rootless" not in tags, f"{name} must stay on the shared runner for now"
        else:
            assert "rootless" in tags, f"{path.name}: {name} does not carry the rootless tag"
    assert UNTAGGED_ALLOW_LIST <= seen, "the allow-list names a job that no longer exists"


def test_no_job_uses_docker_in_docker(pipeline):
    """The rootless runner cannot start Docker-in-Docker, so nothing may ask for it."""
    assert "services" not in pipeline
    assert "services" not in pipeline.get("default", {})
    for path, name, job in all_jobs():
        assert "services" not in job, f"{path.name}: {name} declares services"
        image = image_name(job) or ""
        last = image.split("@")[0].split("/")[-1]
        assert last.split(":")[0] != "docker", f"{path.name}: {name} runs in the docker image {image}"
        assert not any(key.startswith("DOCKER_") for key in job.get("variables", {})), (
            f"{path.name}: {name} still sets Docker-in-Docker variables"
        )


@pytest.mark.parametrize("hidden", [".buildah", ".skopeo"])
def test_the_build_and_publish_tools_are_pinned_to_a_version(pipeline, hidden):
    """The upstream buildah regression reached everyone through `latest`."""
    image = image_name(resolve(pipeline, hidden))
    repo, _, tag = image.rpartition(":")
    assert repo in (BUILDAH_IMAGE_REPO, SKOPEO_IMAGE_REPO), image
    assert tag and tag != "latest", f"{hidden} must pin its image to a version, not {image}"
    assert tag.startswith("v") and tag[1].isdigit(), f"{hidden} image tag {tag} is not a version"


def test_buildah_storage_conf_has_no_mount_program():
    """With mount_program set, buildah calls fuse-overlayfs, which the runner cannot run."""
    import tomllib

    text = STORAGE_CONF.read_text(encoding="utf-8")
    settings = [line for line in text.splitlines() if line.strip() and not line.lstrip().startswith("#")]
    assert not any("mount_program" in line for line in settings)

    def keys(table):
        for key, value in table.items():
            yield key
            if isinstance(value, dict):
                yield from keys(value)

    assert "mount_program" not in set(keys(tomllib.loads(text)))


def test_every_buildah_build_passes_layers(pipeline):
    """Without --layers the session image is two layers, one of them nearly all of it."""
    found = 0
    for name in pipeline:
        if not isinstance(pipeline[name], dict) or name in GLOBAL_KEYWORDS:
            continue
        text = " ".join(script_text(resolve(pipeline, name)).split())
        for chunk in text.split("buildah build")[1:]:
            found += 1
            command = chunk.split(" -f ")[0]
            assert "--layers" in command.split(), f"{name}: buildah build without --layers"
    assert found, "no buildah build found at all"


def test_each_image_is_built_by_exactly_one_job(jobs):
    """"One build per image per tag pipeline" is the other half of #189."""
    for recipe, builder in BUILDERS.items():
        builders = [name for name, job in jobs.items() if not is_rehearsal(name) and recipe in builds_in(job)]
        assert builders == [builder], f"{recipe} is built by {builders}"
        rehearsals = [name for name, job in jobs.items() if is_rehearsal(name) and recipe in builds_in(job)]
        assert rehearsals == [REHEARSAL_PREFIX + builder], f"{recipe} is rehearsed by {rehearsals}"


@pytest.mark.parametrize("job", PUBLISH_JOBS)
def test_publish_jobs_promote_with_skopeo_and_never_build(jobs, job):
    """The regression that is invisible in a green pipeline."""
    resolved = jobs[job]
    assert image_name(resolved).startswith(SKOPEO_IMAGE_REPO + ":")
    assert builds_in(resolved) == []
    assert "buildah" not in script_text(resolved)
    assert "ci-image.sh promote" in script_text(resolved)


@pytest.mark.parametrize("job", PUBLISH_JOBS)
def test_publish_jobs_promote_the_digest_their_build_job_recorded(jobs, job):
    build_job, variable = PROMOTION[job]
    publish = script_text(jobs[job])
    build = script_text(jobs[build_job])

    assert f'"${{{variable}}}"' in publish, f"{job} must promote the digest {build_job} records"
    assert f"ci-image.sh digest image.digest {variable}" in build, (
        f"{build_job} must write {variable}, which {job} reads"
    )
    assert jobs[job].get("dependencies") == [build_job]
    assert "needs" not in jobs[job]


def test_no_job_uses_needs(jobs):
    for name, job in jobs.items():
        assert "needs" not in job, f"{name} uses needs:"


@pytest.mark.parametrize("job", BUILD_JOBS)
def test_build_jobs_carry_the_digest_forward_as_a_dotenv_report(jobs, job):
    assert jobs[job]["artifacts"]["reports"]["dotenv"] == "build.env"


def test_the_images_carry_their_digests_in_distinct_variables(jobs):
    """Distinct artifacts, distinct digests — and a dotenv variable is pipeline-global."""
    by_build = {}
    for build_job, variable in PROMOTION.values():
        assert by_build.setdefault(build_job, variable) == variable, f"{build_job} has two digest variables"
    variables = list(by_build.values())
    assert sorted(by_build) == sorted(BUILD_JOBS)
    assert len(set(variables)) == len(variables), f"digest variables collide: {variables}"
    for job, (build_job, variable) in PROMOTION.items():
        others = [other for other in variables if other != variable]
        for name in (job, build_job):
            assert not any(other in script_text(jobs[name]) for other in others), (
                f"{name} uses a digest variable belonging to the other image"
            )


def test_release_tags_are_written_only_by_the_publish_stage(jobs):
    """The build stage pushes the commit tag; the release tags belong to publish."""
    for name, job in jobs.items():
        written = script_text(job) + "\n" + "\n".join(str(v) for v in (job.get("variables") or {}).values())
        if is_rehearsal(name):
            assert "CI_COMMIT_TAG" not in written, f"{name} must not write the release tag"
            continue
        if job.get("stage") == "publish":
            continue
        assert "CI_COMMIT_TAG" not in written, f"{name} must not write the release tag"
        assert "latest" not in written, f"{name} must not write latest"


def mr_changes(pipeline, job):
    return next(
        rule["changes"]
        for rule in pipeline[job]["rules"]
        if rule.get("if") == '$CI_PIPELINE_SOURCE == "merge_request_event"'
    )


def test_the_core_and_addon_builds_run_on_merge_requests_that_change_how_they_are_invoked(pipeline):
    """Otherwise a change to these jobs first runs after the merge (#189)."""
    core_changes = mr_changes(pipeline, "build-core-container")
    for path in (".gitlab-ci.yml", "scripts/ci-image.sh", "Containerfile"):
        assert path in core_changes, f"{path} must trigger build-core-container on a merge request"
    addon_changes = mr_changes(pipeline, "build-platform-addon")
    for path in (".gitlab-ci.yml", "scripts/ci-image.sh", "Containerfile.addons", "Ctl/container/platform-entrypoint.sh"):
        assert path in addon_changes, f"{path} must trigger build-platform-addon on a merge request"


@pytest.mark.parametrize("job", ["build-core-container", "build-platform-addon", "build-matrix-bridge-container"])
def test_merge_request_builds_run_when_the_buildah_storage_conf_changes(pipeline, job):
    """The storage configuration is an input to every build, like the recipe."""
    assert "ci/buildah/storage.conf" in mr_changes(pipeline, job)


@pytest.mark.parametrize("job", ["build-core-container", "build-matrix-bridge-container"])
def test_merge_request_builds_run_when_the_scripts_they_run_change(pipeline, job):
    """Both record a digest with ci-image.sh, and both recipes run the version stamp."""
    changes = mr_changes(pipeline, job)
    for path in ("scripts/ci-image.sh", "scripts/stamp-version.sh"):
        assert path in changes, f"{path} must trigger {job} on a merge request"


def test_the_promotion_script_is_executable():
    assert CI_IMAGE_SH.is_file(), f"{CI_IMAGE_SH} is missing"
    assert os.access(CI_IMAGE_SH, os.X_OK), f"{CI_IMAGE_SH} is not executable"


def test_the_promotion_script_is_posix_sh():
    """It runs in the buildah and skopeo job images, which promise no bash."""
    assert CI_IMAGE_SH.read_text(encoding="utf-8").startswith("#!/bin/sh\n")
    dash = shutil.which("dash") or shutil.which("sh")
    result = subprocess.run([dash, "-n", str(CI_IMAGE_SH)], capture_output=True, text=True)
    assert result.returncode == 0, result.stderr


# --- the next-release tag (#758) ----------------------------------------------


def next_release_rule(pipeline):
    (rule,) = pipeline[NEXT_RELEASE_RULE_JOB]["rules"]
    return rule


def test_the_next_release_rule_matches_pushes_to_the_branch_and_sets_the_local_version(pipeline):
    """Pushes only: a hand-started pipeline on the branch belongs to a rehearsal."""
    rule = next_release_rule(pipeline)
    terms = [term.strip() for term in rule["if"].split("&&")]
    assert terms == ['$CI_COMMIT_BRANCH == "prep-release"', '$CI_PIPELINE_SOURCE == "push"']
    assert rule["variables"] == {"LMER_CI_STAMP_COMMIT": "${CI_COMMIT_SHA}"}
    assert set(rule) == {"if", "variables"}


def test_the_branch_is_named_in_exactly_one_place():
    """The rename to next-release must stay a one-line change."""
    lines = [
        line for line in CI_FILE.read_text(encoding="utf-8").splitlines()
        if "prep-release" in line and not line.lstrip().startswith("#")
    ]
    assert len(lines) == 1, lines
    assert lines[0].strip().startswith("if: ")


@pytest.mark.parametrize("job", NEXT_RELEASE_JOBS)
def test_next_release_promotes_run_only_on_the_next_release_rule(pipeline, jobs, job):
    assert jobs[job]["rules"] == [next_release_rule(pipeline)]


RULES_THAT_CANNOT_MATCH_A_BRANCH_PUSH = {
    "$CI_COMMIT_TAG",
    "$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH",
    '$CI_PIPELINE_SOURCE == "merge_request_event"',
}


@pytest.mark.parametrize("job", BUILD_JOBS)
def test_every_image_is_built_on_the_next_release_branch(pipeline, jobs, job):
    assert next_release_rule(pipeline) in jobs[job]["rules"], f"{job} does not build on the next-release branch"


@pytest.mark.parametrize("job", BUILD_JOBS)
def test_no_earlier_rule_can_take_a_next_release_push(pipeline, jobs, job):
    rules = jobs[job]["rules"]
    earlier = rules[:rules.index(next_release_rule(pipeline))]
    for rule in earlier:
        assert rule["if"] in RULES_THAT_CANNOT_MATCH_A_BRANCH_PUSH, (
            f"{job}: rule {rule['if']!r} precedes the next-release rule and may match its pushes"
        )


@pytest.mark.parametrize("job", NEXT_RELEASE_JOBS)
def test_next_release_promotes_write_only_the_next_release_tag(jobs, job):
    resolved = jobs[job]
    assert resolved["variables"]["LMER_CI_PROMOTE_TAGS"] == EXPECTED_NEXT_RELEASE_TAGS[job]
    written = script_text(resolved) + "\n" + "\n".join(str(v) for v in resolved["variables"].values())
    assert "CI_COMMIT_TAG" not in written, f"{job} must not write the release tag"
    assert "latest" not in written, f"{job} must not write latest"


def test_only_the_next_release_promotes_write_the_next_release_tag(jobs):
    for name, job in jobs.items():
        if name in NEXT_RELEASE_JOBS:
            continue
        written = script_text(job) + "\n" + "\n".join(str(v) for v in (job.get("variables") or {}).values())
        assert NEXT_RELEASE_TAG not in written, f"{name} writes {NEXT_RELEASE_TAG}"


def test_next_release_and_release_record_separate_environments(jobs):
    """Release history in container-registry stays the releases."""
    for job in NEXT_RELEASE_JOBS:
        assert jobs[job]["environment"] == {"name": NEXT_RELEASE_TAG}
    for job in RELEASE_PUBLISH_JOBS:
        assert jobs[job]["environment"] == {"name": "container-registry"}


@pytest.mark.parametrize("job", BUILD_JOBS)
def test_every_build_derives_and_passes_the_local_version_label(jobs, job):
    """Empty unless the next-release rule set a commit, so other builds are unchanged."""
    lines = [line.strip() for line in script_lines(jobs[job])]
    assert LOCAL_VERSION_LINE in lines
    text = " ".join(script_text(jobs[job]).split())
    assert text.index(LOCAL_VERSION_LINE) < text.index("buildah build")
    if job != "build-platform-addon":
        assert LOCAL_VERSION_ARG in text


@pytest.mark.parametrize(
    ("job", "suffix"),
    [
        ("build-container", ""),
        ("build-core-container", "-core"),
        ("build-platform-addon", ""),
    ],
)
def test_stamped_builds_tag_the_seven_digit_sha(jobs, job, suffix):
    """The tag an installed next-release lmer resolves (#758)."""
    text = script_text(jobs[job])
    assert 'if [ -n "${LMER_LOCAL_VERSION}" ]; then' in text
    assert f'"docker://${{LMER_CI_IMAGE_REPO}}:${{LMER_LOCAL_VERSION#g}}{suffix}"' in text
    assert '[ "$(cat image7.digest)" != "$(cat image.digest)" ]' in text


def test_only_the_next_release_rule_and_rehearsals_set_the_stamp_commit(pipeline, jobs):
    """A job variable would stamp every build of that job — release tags included."""
    for name, job in jobs.items():
        variables = job.get("variables") or {}
        if is_rehearsal(name) and "build" in name:
            assert variables.get("LMER_CI_STAMP_COMMIT") == "${CI_COMMIT_SHA}", (
                f"{name} must exercise the version stamp"
            )
        else:
            assert "LMER_CI_STAMP_COMMIT" not in variables, f"{name} sets LMER_CI_STAMP_COMMIT itself"
    assert "LMER_CI_STAMP_COMMIT" not in pipeline["variables"]


@pytest.mark.parametrize("job", ["build-container", "build-core-container"])
def test_session_and_core_builds_bake_their_commit(jobs, job):
    """Both Containerfile stages bake LMER_BUILD_COMMIT into BUILD_INFO."""
    assert "--build-arg LMER_BUILD_COMMIT=${CI_COMMIT_SHA}" in script_text(jobs[job])


def _stage_slice(text: str, start_marker: str, end_marker: str) -> list[str]:
    return text.split(start_marker, 1)[1].split(end_marker, 1)[0].splitlines()


@pytest.mark.parametrize(
    ("label", "lines_loader", "install"),
    [
        pytest.param(
            "Containerfile:core",
            lambda: _stage_slice(
                CONTAINERFILE.read_text(encoding="utf-8"),
                "FROM core-os AS core",
                "FROM core-os AS base-os",
            ),
            "uv sync --no-cache",
            id="Containerfile-core",
        ),
        pytest.param(
            "Containerfile:base",
            lambda: _stage_slice(
                CONTAINERFILE.read_text(encoding="utf-8"),
                "FROM base-os AS base",
                "FROM base AS dev",
            ),
            "uv sync --no-cache",
            id="Containerfile-base",
        ),
        pytest.param(
            "Dockerfile.matrix-bridge",
            lambda: MATRIX_BRIDGE_RECIPE.read_text(encoding="utf-8").splitlines(),
            "pip install --no-cache-dir '.[matrix]'",
            id="Dockerfile.matrix-bridge",
        ),
    ],
)
def test_each_recipe_stamps_the_version_before_installing_and_checks_it(label, lines_loader, install):
    """The stamp has to land before the install reads pyproject.toml, and the
    build itself confirms the installed metadata carries the label."""
    lines = lines_loader()

    def first(predicate, what):
        for number, line in enumerate(lines):
            if predicate(line):
                return number
        raise AssertionError(f"{label}: no {what}")

    arg = first(lambda line: line.strip() == "ARG LMER_LOCAL_VERSION=", "ARG LMER_LOCAL_VERSION=")
    stamp = first(
        lambda line: line.startswith("RUN ")
        and "stamp-version.sh pyproject.toml" in line and '"${LMER_LOCAL_VERSION}"' in line,
        "stamp-version.sh run",
    )
    installed = first(lambda line: install in line, install)
    assert arg < stamp < installed
    assert not any(line.startswith("FROM ") for line in lines[arg:installed]), (
        f"{label}: a stage boundary separates ARG LMER_LOCAL_VERSION from the install"
    )
    check = "\n".join(lines[installed:installed + 4])
    assert 'm.version("lmer")' in check and '"${LMER_LOCAL_VERSION}"' in check, (
        f"{label}: the install is not followed by the installed-version check"
    )


# --- rehearsal guards ---------------------------------------------------------


def test_the_rehearsal_jobs_are_exactly_the_named_twins(jobs):
    assert sorted(name for name in jobs if is_rehearsal(name)) == sorted(REHEARSAL_JOBS)


@pytest.mark.parametrize("name", sorted(REHEARSAL_JOBS))
def test_a_rehearsal_job_writes_only_under_the_rehearsal_path(jobs, name):
    variables = jobs[name].get("variables") or {}
    destination = variables.get("LMER_CI_IMAGE_REPO") or variables.get("LMER_CI_PROMOTE_REPO")
    assert destination, f"{name} sets no destination"
    assert destination.startswith("${CI_REGISTRY_IMAGE}" + REHEARSAL_PATH), (
        f"{name} writes to {destination}, outside {REHEARSAL_PATH}"
    )
    for key in ("LMER_CI_IMAGE_REPO", "LMER_CI_PROMOTE_REPO"):
        if key in variables:
            assert REHEARSAL_PATH in variables[key], f"{name}: {key} is not a rehearsal repository"


@pytest.mark.parametrize("name", sorted(n for n in REHEARSAL_JOBS if "publish" in n))
def test_a_rehearsal_promotes_only_rehearsal_tags(jobs, name):
    tags = jobs[name]["variables"]["LMER_CI_PROMOTE_TAGS"].split()
    assert tags, f"{name} promotes no tags"
    assert all(tag.startswith("rehearsal-") for tag in tags), f"{name} promotes {tags}"


def test_destination_variables_carry_the_project_prefix():
    """A project, group or instance CI/CD variable outranks a job variable."""
    text = CI_FILE.read_text(encoding="utf-8")
    bare = re.findall(r"(?<![A-Z_])(?:IMAGE_REPO|IMAGE_TAG|PROMOTE_REPO|PROMOTE_TAGS)\b", text)
    assert not bare, f"un-prefixed destination variables in {CI_FILE.name}: {sorted(set(bare))}"


@pytest.mark.parametrize("name", sorted(REHEARSAL_JOBS))
def test_a_rehearsal_job_records_no_deployment(jobs, name):
    assert "environment" not in jobs[name]


@pytest.mark.parametrize("name", sorted(REHEARSAL_JOBS))
def test_a_rehearsal_jobs_only_rule_is_the_rehearsal_rule(pipeline, jobs, name):
    assert jobs[name]["rules"] == pipeline[".rehearsal"]["rules"]
    assert len(jobs[name]["rules"]) == 1


def test_the_rehearsal_rule_keeps_tags_and_the_default_branch_out(pipeline):
    (rule,) = pipeline[".rehearsal"]["rules"]
    expression = rule["if"]
    terms = [term.strip() for term in expression.split("&&")]
    assert "$CI_COMMIT_BRANCH" in terms
    assert "$CI_COMMIT_BRANCH != $CI_DEFAULT_BRANCH" in terms
    assert "$CI_PIPELINE_SOURCE =~ /^(web|api)$/" in terms
    assert f"${REHEARSAL_VARIABLE} =~ /^(1|true|yes)$/i" in terms
    assert "||" not in expression
    assert set(rule) == {"if"}


def test_no_real_job_mentions_the_rehearsal(jobs):
    for name, job in jobs.items():
        if is_rehearsal(name):
            continue
        for key in ("rules", "variables", "script", "before_script"):
            text = yaml.safe_dump(job.get(key))
            assert REHEARSAL_VARIABLE not in text, f"{name}: {key} mentions {REHEARSAL_VARIABLE}"
            assert REHEARSAL_PATH not in text, f"{name}: {key} mentions {REHEARSAL_PATH}"


@pytest.mark.parametrize("name", sorted(REHEARSAL_JOBS))
def test_a_rehearsal_runs_the_same_body_as_its_real_twin(jobs, name):
    twin = REHEARSAL_JOBS[name]
    for key in ("script", "image", "before_script", "artifacts", "tags"):
        assert jobs[name].get(key) == jobs[twin].get(key), f"{name} differs from {twin} in {key}"
    assert jobs[name]["stage"] == jobs[twin]["stage"]


@pytest.mark.parametrize("name", sorted(n for n in REHEARSAL_JOBS if "publish" in n))
def test_a_rehearsal_publish_depends_only_on_its_rehearsal_build(jobs, name):
    build = PROMOTION[REHEARSAL_JOBS[name]][0]
    assert jobs[name].get("dependencies") == [REHEARSAL_PREFIX + build]
    assert all(is_rehearsal(dependency) for dependency in jobs[name]["dependencies"])


# --- the top level and auto-cancel --------------------------------------------

FROZEN_BLOCKS = {
    "pytest": "d26dfa83ba66816090339fdf94051b961e8c60cfe0f8098e944f7828fab227f2",
    "variables": "cfa57ffabb97df08ac2105eb6c7c5de27402bbd9d236c534f905f1342ee0153f",
}


def block_digest(value):
    import hashlib

    return hashlib.sha256(json.dumps(value, sort_keys=True).encode("utf-8")).hexdigest()


@pytest.mark.parametrize("block", sorted(FROZEN_BLOCKS))
def test_the_pytest_entry_and_top_level_variables_have_not_moved(pipeline, block):
    assert block_digest(pipeline[block]) == FROZEN_BLOCKS[block], (
        f"{block} changed: that moves the gate's baseline pin and needs the operator's re-audit"
    )


def test_default_holds_only_its_image_and_interruptible(pipeline):
    assert set(pipeline["default"]) == {"image", "interruptible"}
    assert pipeline["default"]["interruptible"] is True


def test_workflow_holds_only_the_auto_cancel_setting(pipeline):
    assert pipeline["workflow"] == {"auto_cancel": {"on_new_commit": "interruptible"}}


def test_only_publish_jobs_are_protected_from_auto_cancel(pipeline, jobs):
    publish = []
    for name, job in jobs.items():
        interruptible = job.get("interruptible", pipeline["default"]["interruptible"])
        if job["stage"] == "publish":
            publish.append(name)
            assert interruptible is False, f"{name} is a publish job and must not be interruptible"
        else:
            assert interruptible is True, f"{name} must be interruptible"
    expected = {"publish-pypi", *PUBLISH_JOBS, *(n for n in REHEARSAL_JOBS if "publish" in n)}
    assert set(publish) == expected


def test_no_job_sets_interruptible_inside_a_rule(pipeline):
    for name, definition in pipeline.items():
        if not isinstance(definition, dict):
            continue
        for rule in definition.get("rules", []) or []:
            assert "interruptible" not in rule, f"{name} sets interruptible inside a rule"


# build-package carries the control UI into the wheel (issue 798): built before
# `uv build` on every pipeline the job runs on, checked after it.

def test_build_package_builds_the_ui_before_the_wheel_and_checks_it_after(jobs):
    script = [str(line) for line in jobs["build-package"]["script"]]
    ui = script.index("uv run --frozen --no-dev python ci/build_ui_bundle.py")
    build = script.index("uv build")
    check = script.index("python ci/check_dist_ui.py dist/")
    assert ui < build < check
    assert (REPO_ROOT / "ci" / "build_ui_bundle.py").is_file()
    assert (REPO_ROOT / "ci" / "check_dist_ui.py").is_file()


def test_build_package_still_runs_on_merge_requests_default_branch_and_tags(jobs):
    rules = [rule["if"] for rule in jobs["build-package"]["rules"]]
    assert rules == [
        '$CI_PIPELINE_SOURCE == "merge_request_event"',
        "$CI_COMMIT_TAG",
        "$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH",
    ]
