"""Tests for Containerfile configuration."""
import re
import tomllib

import pytest
from pathlib import Path


class TestContainerfile:
    """Test Containerfile structure and content."""

    def test_containerfile_exists(self, project_root):
        """Verify Containerfile exists."""
        containerfile = project_root / "Containerfile"
        assert containerfile.exists(), "Containerfile not found"
        assert containerfile.is_file(), "Containerfile is not a file"

    def test_containerfile_base_image(self, project_root):
        """Verify correct base image is used."""
        containerfile = project_root / "Containerfile"
        content = containerfile.read_text()
        assert "FROM oraclelinux:9-slim-fips" in content, "Base image should be Oracle Linux 9-slim-fips"

    def test_containerfile_fips_enabled(self, project_root):
        """Verify FIPS mode is configured."""
        containerfile = project_root / "Containerfile"
        content = containerfile.read_text()

        # Check FIPS setup - 9-slim-fips base image has FIPS pre-configured
        assert "9-slim-fips" in content, "Not using FIPS-enabled base image"
        assert "OPENSSL_FIPS=1" in content, "OPENSSL_FIPS environment variable not set"

    def test_containerfile_non_root_user(self, project_root):
        """Verify container runs as non-root user."""
        containerfile = project_root / "Containerfile"
        content = containerfile.read_text()

        # Check user creation and switch
        assert "useradd" in content, "Non-root user not created"
        assert "USER developer" in content, "Container not switched to non-root user"
        assert "WORKDIR /Agents/global" in content, "Working directory not set for user"

    def test_containerfile_python_setup(self, project_root):
        """Verify Python environment is properly configured."""
        containerfile = project_root / "Containerfile"
        content = containerfile.read_text()

        # Check Python installation
        assert "python3" in content.lower(), "Python not installed"
        assert "uv" in content, "uv package manager not installed"
        assert "uv venv" in content, "Virtual environment not created"
        assert "uv sync" in content, "Dependencies not synchronized"

    def test_containerfile_security_settings(self, project_root):
        """Verify security settings in Containerfile."""
        containerfile = project_root / "Containerfile"
        content = containerfile.read_text()

        # Security checks
        assert "PYTHONHASHSEED=0" in content, "Python hash seed not set"
        assert "/etc/sudoers" in content, "Sudo configuration missing"

        # Check for proper file ownership
        assert "--chown=developer:developer" in content, "File ownership not properly set"

    def test_containerfile_entrypoint(self, project_root):
        """Verify entrypoint configuration."""
        containerfile = project_root / "Containerfile"
        content = containerfile.read_text()

        assert "ENTRYPOINT" in content, "No ENTRYPOINT defined"
        assert "entrypoint.sh" in content, "Entrypoint script not configured"
        assert "CMD" in content, "No default CMD defined"

    def test_containerfile_hooks_installation(self, project_root):
        """Verify hooks setup is documented in container."""
        containerfile = project_root / "Containerfile"
        content = containerfile.read_text()

        # Pre-commit is now installed at runtime when in a git repo
        assert "pre-commit" in content or "Note: pre-commit" in content, "No mention of pre-commit hooks"
        # Custom hooks can be installed via the Makefile target
        assert "entrypoint.sh" in content, "Entrypoint script not configured"

    def test_dockerignore_updated(self, project_root):
        """Verify .dockerignore references Containerfile."""
        dockerignore = project_root / ".dockerignore"
        if dockerignore.exists():
            content = dockerignore.read_text()
            assert "Containerfile" in content or "Dockerfile" not in content, \
                ".dockerignore should reference Containerfile, not Dockerfile"

    def test_no_dockerfile_references(self, project_root):
        """Verify no remaining references to Dockerfile."""
        # Files that should not reference Dockerfile
        files_to_check = [
            project_root / "README.md",
            project_root / "DOCKER.md",
            project_root / "tests" / "test_security.py",
            project_root / "tests" / "test_integration.py"
        ]

        for file_path in files_to_check:
            if file_path.exists():
                content = file_path.read_text()
                # Allow Dockerfile in comments or documentation about migration
                lines_with_dockerfile = [
                    line for line in content.split('\n')
                    if 'Dockerfile' in line and 'Containerfile' not in line
                ]
                for line in lines_with_dockerfile:
                    # Skip if it's a comment about the rename
                    if any(word in line.lower() for word in ['renamed', 'moved', 'was', 'legacy']):
                        continue
                    assert False, f"{file_path} still references Dockerfile: {line}"


class TestPyYamlEntrypointGuarantee:
    """The bare `python3` the host CLI invokes in-container must have PyYAML.

    The Containerfile guarantees this explicitly (commented build gate), not
    as an accident of PATH ordering. The in-image import check itself lives in
    the doctor container-gated tests; here we only assert the Containerfile
    carries the guarantee.
    """

    def test_containerfile_has_commented_pyyaml_guarantee(self, project_root):
        content = (project_root / "Containerfile").read_text()
        assert "PyYAML guarantee" in content, \
            "Containerfile missing the commented PyYAML guarantee"

    def test_containerfile_asserts_python3_is_venv(self, project_root):
        """The build gate pins bare `python3` to the uv-synced venv."""
        content = (project_root / "Containerfile").read_text()
        assert '[ "$(command -v python3)" = "/Agents/global/.venv/bin/python3" ]' in content, \
            "Containerfile build gate does not assert python3 resolves to the venv"
        assert "import sys, yaml" in content, \
            "Containerfile build gate does not import yaml"

    def test_guarantee_runs_after_path_env_and_final_sync(self, project_root):
        """The gate must validate the final state: after ENV PATH and uv sync."""
        content = (project_root / "Containerfile").read_text()
        path_env = content.index('ENV PATH="/opt/tools/bin')
        final_sync = content.rindex("uv sync")
        gate = content.index("PyYAML guarantee")
        assert path_env < gate, "PyYAML build gate must come after the ENV PATH line"
        assert final_sync < gate, "PyYAML build gate must come after the final uv sync"

    def test_venv_path_precedes_system_bin(self, project_root):
        """/Agents/global/.venv/bin must appear in ENV PATH (ahead of /usr/bin)."""
        content = (project_root / "Containerfile").read_text()
        env_line = next(
            line for line in content.splitlines()
            if line.startswith('ENV PATH=')
        )
        assert "/Agents/global/.venv/bin" in env_line, \
            "venv bin dir missing from ENV PATH"
        # ${PATH} (which holds /usr/bin) is appended last, so venv wins
        assert env_line.rstrip('"').endswith("${PATH}"), \
            "ENV PATH must append the inherited PATH last so the venv wins"

    def test_pyproject_declares_pyyaml(self, project_root):
        """The venv only carries PyYAML because pyproject.toml requires it."""
        content = (project_root / "pyproject.toml").read_text()
        assert "pyyaml>=6.0" in content, "pyproject.toml no longer requires pyyaml>=6.0"


class TestContainerLimitsDerived:
    """CONTAINER_LIMITS comes from the cgroup at shell startup, not from a literal.

    CPU, memory and pids limits are per-run settings, so any value written into
    ~/.bashrc at build time is wrong for every run that overrides one.
    """

    def test_no_baked_container_limits_literal(self, project_root):
        content = (project_root / "Containerfile").read_text()
        assert 'CONTAINER_LIMITS="CPU:' not in content, \
            "Containerfile still bakes a literal CONTAINER_LIMITS value into ~/.bashrc"

    def test_bashrc_sources_container_limits_script(self, project_root):
        content = (project_root / "Containerfile").read_text()
        assert ". /home/developer/container-limits.sh /sys/fs/cgroup' >> ~/.bashrc" in content, \
            "~/.bashrc does not source container-limits.sh with an explicit cgroup root"

    def test_container_limits_script_is_copied_and_executable(self, project_root):
        content = (project_root / "Containerfile").read_text()
        assert (
            "COPY --chown=developer:developer Ctl/container/container-limits.sh "
            "/home/developer/container-limits.sh"
        ) in content, "container-limits.sh is not copied into the image"
        chmod_line = next(
            line for line in content.splitlines()
            if line.startswith("RUN chmod +x /home/developer/entrypoint.sh")
        )
        assert "/home/developer/container-limits.sh" in chmod_line, \
            "container-limits.sh is not chmod +x'd alongside the entrypoint"

    def test_script_exists_in_repo(self, project_root):
        script = project_root / "Ctl" / "container" / "container-limits.sh"
        assert script.is_file(), "Ctl/container/container-limits.sh not found"


class TestBuildProvenanceBaked:
    def test_containerfile_bakes_build_commit(self):
        content = (Path(__file__).parent.parent / "Containerfile").read_text()
        assert "ARG LMER_BUILD_COMMIT" in content
        assert "ENV LMER_BUILD_COMMIT" in content
        assert "/Agents/global/BUILD_INFO" in content


class TestCodexManagedHooks:
    """lmer's hook is trusted without trusting arbitrary repository hooks."""

    def test_image_installs_system_requirements(self, project_root):
        content = (project_root / "Containerfile").read_text()
        assert (
            "COPY --chown=root:root agent-files/codex/requirements.toml "
            "/etc/codex/requirements.toml"
            in content
        )
        base_os = content.split("FROM core-os AS base-os")[1].split("FROM base-os AS base")[0]
        assert base_os.index("USER root") < base_os.index("/etc/codex/requirements.toml") < base_os.index(
            "USER developer"
        ), "system requirements must be installed while base-os is still root"

    def test_requirements_enable_only_the_lmer_ask_guard(self, project_root):
        path = project_root / "agent-files" / "codex" / "requirements.toml"
        requirements = tomllib.loads(path.read_text())
        assert requirements["feature_requirements"]["hooks"] is True, (
            "managed Stop hooks must not be disabled by a lower config layer"
        )
        assert requirements["hooks"]["managed_dir"] == "/Agents/global/hooks"
        stop = requirements["hooks"]["Stop"]
        assert len(stop) == 1
        assert stop[0]["hooks"] == [
            {
                "type": "command",
                "command": "python3 /Agents/global/hooks/codex_ask_guard.py",
                "timeout": 3600,
                "statusMessage": "Waiting for the operator's lmer-ask answer",
            }
        ]
        assert "allow_managed_hooks_only" not in requirements, (
            "user and project hooks must keep their ordinary trust path"
        )


class TestContainerfileSizeHygiene:
    """Guard against image-bloat regressions in Containerfile and .dockerignore."""

    def test_dockerignore_excludes_local_state_and_nested_pycache(self, project_root):
        """Local worktrees, container-home, and nested __pycache__ must stay out of build context."""
        ignored = [
            entry
            for line in (project_root / ".dockerignore").read_text(encoding="utf-8").splitlines()
            if not line.lstrip().startswith("#")
            for entry in line.split()
        ]
        for pattern in (".worktrees/", "container-home/", "**/__pycache__/"):
            assert pattern in ignored, f".dockerignore missing {pattern!r}"

    def test_microdnf_installs_disable_docs_and_weak_deps(self, project_root):
        """Every microdnf install across Containerfile and Containerfile.addons disables docs & weak deps."""
        combined = (
            (project_root / "Containerfile").read_text(encoding="utf-8")
            + "\n"
            + (project_root / "Containerfile.addons").read_text(encoding="utf-8")
        )
        non_comment = "\n".join(
            line for line in combined.splitlines() if not line.lstrip().startswith("#")
        )
        collapsed = re.sub(r"\\\n\s*", " ", non_comment)
        install_cmds = [
            seg.strip()
            for line in collapsed.splitlines()
            for seg in re.split(r"\s*(?:&&|;)\s*", line)
            if re.search(r"\bmicrodnf\b.*\binstall\b", seg)
        ]
        assert len(install_cmds) >= 7
        for cmd in install_cmds:
            assert "--nodocs" in cmd, f"microdnf install missing --nodocs: {cmd}"
            assert "--setopt=install_weak_deps=0" in cmd, (
                f"microdnf install missing --setopt=install_weak_deps=0: {cmd}"
            )

    def test_multistage_targets_and_python_314(self, project_root):
        """Containerfile defines uv-builder, core-os, core, base-os, base, dev, browser, default(base) stages."""
        content = (project_root / "Containerfile").read_text(encoding="utf-8")
        assert "FROM oraclelinux:9-slim-fips AS uv-builder" in content
        assert "FROM oraclelinux:9-slim-fips AS core-os" in content
        assert "FROM core-os AS core" in content
        assert "FROM core-os AS base-os" in content
        assert "FROM base-os AS base" in content
        assert "FROM base AS dev" in content
        assert "FROM dev AS browser" in content
        assert content.rstrip().splitlines()[-1] == "FROM base AS default"
        assert "python3.14" in content

        core_os_and_core = content.split("FROM oraclelinux:9-slim-fips AS core-os")[1].split(
            "FROM core-os AS base-os"
        )[0]
        for excluded_from_core in (
            "/usr/local/bin/gh",
            "/usr/local/bin/glab",
            "/etc/sudoers",
            "NOPASSWD",
            "entrypoint.sh",
            "gcc-c++",
            "podman-remote",
            "playwright",
        ):
            assert excluded_from_core not in core_os_and_core, (
                f"core stages must stay minimal and unprivileged (found {excluded_from_core})"
            )
        assert "procps-ng" in core_os_and_core

        base_section = content.split("FROM core-os AS base-os")[1].split("FROM base AS dev")[0]
        for bloated in ("gcc-c++", "xorg-x11-server-Xvfb", "podman-remote", "playwright"):
            assert bloated not in base_section, f"base stage must stay minimal (found {bloated})"
        assert "/usr/local/bin/gh" in base_section
        assert "/usr/local/bin/glab" in base_section
        assert "/opt/tools/bin/ /opt/tools/bin/" in base_section
        assert "/etc/sudoers" in base_section
        # gh/glab bytes are pinned per arch in the Containerfile, not taken from
        # the release's own checksum file (a re-uploaded asset must fail the build).
        for arg in ("GH_SHA256_AMD64", "GH_SHA256_ARM64", "GLAB_SHA256_AMD64", "GLAB_SHA256_ARM64"):
            assert re.search(rf"^ARG {arg}=[0-9a-f]{{64}}$", base_section, re.M), f"missing pinned {arg}"
        assert "checksums.txt" not in base_section

        addons_content = (project_root / "Containerfile.addons").read_text(encoding="utf-8")
        for forbidden in ("mise", "actionlint"):
            # Word-bounded so "promise"/"compromised" in a comment do not trip it.
            pattern = rf"\b{forbidden}\b"
            assert not re.search(pattern, content, re.I), f"Containerfile must not reference {forbidden}"
            assert not re.search(pattern, addons_content, re.I), f"Containerfile.addons must not reference {forbidden}"

        gitlab_ci = (project_root / ".gitlab-ci.yml").read_text(encoding="utf-8")
        github_ci = (project_root / ".github" / "workflows" / "container.yml").read_text(encoding="utf-8")
        assert "--target base" in gitlab_ci
        assert "target: base" in github_ci

    def test_addons_containerfile_defines_scratch_targets(self, project_root):
        """Containerfile.addons defines only version-coupled targets; floating addons live in ghcr.io/lmer2/addons."""
        from lmer_cli.addons import ADDONS

        addons_text = (project_root / "Containerfile.addons").read_text(encoding="utf-8")
        for name, spec in ADDONS.items():
            if spec.versioned:
                assert f"FROM scratch AS {name}" in addons_text, (
                    f"Containerfile.addons missing FROM scratch AS {name}"
                )
            else:
                assert f"FROM scratch AS {name}" not in addons_text, (
                    f"Floating addon {name!r} should come from ghcr.io/lmer2/addons, not Containerfile.addons"
                )

    def test_package_managers_clean_build_caches(self, project_root):
        """npm and uv steps must not bake package caches into images, and mise is never invoked."""
        combined = (
            (project_root / "Containerfile").read_text(encoding="utf-8")
            + "\n"
            + (project_root / "Containerfile.addons").read_text(encoding="utf-8")
        )
        non_comment = "\n".join(
            line for line in combined.splitlines() if not line.lstrip().startswith("#")
        )
        collapsed = re.sub(r"\\\n\s*", " ", non_comment)
        runs = [line for line in collapsed.splitlines() if line.startswith("RUN ")]

        npm_runs = [r for r in runs if re.search(r"\bnpm\s+(?:install|ci)\b", r)]
        assert npm_runs
        for run in npm_runs:
            assert "rm -rf" in run and ".npm" in run, (
                f"npm install/ci RUN must clean npm cache: {run}"
            )

        assert not [r for r in runs if re.search(r"\bmise\b", r)]

        uv_cmds = [
            seg.strip()
            for line in runs
            for seg in re.split(r"\s*(?:&&|;)\s*", line)
            if re.search(r"\buv\s+(?:sync|tool\s+install)\b", seg)
        ]
        assert uv_cmds
        for cmd in uv_cmds:
            assert "--no-cache" in cmd, f"uv command missing --no-cache: {cmd}"

    def test_containerfile_sets_container_host_and_service_addon_comes_from_standalone_registry(
        self, project_root, monkeypatch
    ):
        """Session container sets CONTAINER_HOST; service addon resolves from ghcr.io/lmer2/addons."""
        from lmer_cli.addons import registry_addon_image

        monkeypatch.delenv("LMER_ADDON_REGISTRY", raising=False)
        monkeypatch.delenv("LMER_REGISTRY", raising=False)
        base_cf = (project_root / "Containerfile").read_text(encoding="utf-8")
        addons_cf = (project_root / "Containerfile.addons").read_text(encoding="utf-8")
        assert "ENV CONTAINER_HOST=unix:///run/podman/podman.sock" in base_cf
        assert "FROM scratch AS service" not in addons_cf
        assert registry_addon_image("service") == "ghcr.io/lmer2/addons/service:latest"
        assert "docker-ce" not in base_cf
        assert "docker-ce" not in addons_cf


class TestFallbackRunnerSiblings:
    """The image-baked claude-runner.sh is a fallback for when /Agents/global
    has no runner. It sources helpers from its own directory, so each one must
    be baked beside it or the session loses --add-dir and the global settings.
    """

    def test_every_sourced_sibling_is_copied_beside_the_runner(self, project_root):
        runner = (project_root / "libexec" / "claude-runner.sh").read_text()
        sibling = r'"\$\(dirname "\$0"\)/([\w.-]+)"'
        sourced = set(re.findall(rf"^\s*source {sibling}", runner, re.M))
        for var, name in re.findall(rf"^(\w+)={sibling}$", runner, re.M):
            if re.search(rf'^\s*source "\${var}"', runner, re.M):
                sourced.add(name)
        assert {"claude-trust.sh", "claude-agent-files.sh"} <= sourced, sourced

        content = (project_root / "Containerfile").read_text()
        runner_copy = (
            "COPY --chown=developer:developer libexec/claude-runner.sh "
            "/home/developer/claude-runner.sh"
        )
        assert runner_copy in content
        missing = [
            name for name in sorted(sourced)
            if f"COPY --chown=developer:developer libexec/{name} /home/developer/{name}"
            not in content
        ]
        assert not missing, f"sourced by the fallback runner but not copied beside it: {missing}"
