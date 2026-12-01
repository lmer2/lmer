"""scripts/stamp-version.sh: the next-release version stamp (#758).

Run for real against temporary pyproject files. Its refusals matter more than
its success: they are the paths a green image build never takes, and each one
stands between a malformed input and an image that reports the wrong version.
"""

import os
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).parent.parent
SCRIPT = REPO_ROOT / "scripts" / "stamp-version.sh"

PYPROJECT = """\
[build-system]
requires = ["setuptools>=61.0"]

[project]
name = "lmer"
version = "0.14.0"
description = "x"
"""


def run(path, local):
    return subprocess.run(
        ["sh", str(SCRIPT), str(path), local],
        capture_output=True, text=True, timeout=30,
    )


@pytest.fixture
def pyproject(tmp_path):
    path = tmp_path / "pyproject.toml"
    path.write_text(PYPROJECT, encoding="utf-8")
    return path


def test_an_empty_label_leaves_the_file_untouched(pyproject):
    """Every build that is not a next-release build calls it with an empty label."""
    before = pyproject.read_bytes()
    result = run(pyproject, "")
    assert result.returncode == 0, result.stderr
    assert pyproject.read_bytes() == before
    assert result.stdout == ""


def test_a_short_sha_is_appended_as_the_local_label(pyproject):
    result = run(pyproject, "g1a2b3c4")
    assert result.returncode == 0, result.stderr
    assert pyproject.read_text(encoding="utf-8") == PYPROJECT.replace(
        'version = "0.14.0"', 'version = "0.14.0+g1a2b3c4"'
    )
    assert "0.14.0 -> 0.14.0+g1a2b3c4" in result.stdout


@pytest.mark.parametrize("label", ["g1a2b3c4", "g0123456", "g00ab12c"])
def test_the_stamped_version_survives_pep_440_normalisation(pyproject, label):
    """What the build backend will accept and report unchanged.

    The labels CI writes (`ci-image.sh local-version`) start with `g`. A bare
    all-digit sha would not survive: `+0123456` normalises to `+123456`.
    """
    packaging_version = pytest.importorskip("packaging.version")
    assert run(pyproject, label).returncode == 0
    import tomllib

    version = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"]["version"]
    assert str(packaging_version.Version(version)) == version == f"0.14.0+{label}"
    assert str(packaging_version.Version("0.14.0+0123456")) != "0.14.0+0123456"


@pytest.mark.parametrize(
    "label",
    [
        pytest.param("1A2B3C4D", id="uppercase"),
        pytest.param("1a2b-3c4d", id="dash"),
        pytest.param("1a2b.3c4d", id="dot"),
        pytest.param("1a2b 3c4d", id="space"),
        pytest.param('1a"; rm', id="quote"),
        pytest.param("1a/2b", id="slash"),
    ],
)
def test_a_label_that_is_not_lowercase_alphanumeric_is_refused(pyproject, label):
    before = pyproject.read_bytes()
    result = run(pyproject, label)
    assert result.returncode != 0
    assert "not a lowercase alphanumeric" in result.stderr
    assert pyproject.read_bytes() == before


def test_an_already_stamped_version_is_refused(pyproject):
    """Stamping twice would report `+a+b`, which is no version at all."""
    assert run(pyproject, "g1a2b3c4").returncode == 0
    stamped = pyproject.read_bytes()
    result = run(pyproject, "5e6f7a8b")
    assert result.returncode != 0
    assert "already carries a local label" in result.stderr
    assert pyproject.read_bytes() == stamped


@pytest.mark.parametrize(
    "text",
    [
        pytest.param(PYPROJECT.replace('version = "0.14.0"\n', ""), id="no-version"),
        pytest.param(PYPROJECT + '\n[tool.other]\nversion = "9"\n', id="two-versions"),
        pytest.param(PYPROJECT.replace('version = "0.14.0"', 'version="0.14.0"'), id="unexpected-spacing"),
    ],
)
def test_anything_but_exactly_one_version_line_is_refused(tmp_path, text):
    path = tmp_path / "pyproject.toml"
    path.write_text(text, encoding="utf-8")
    result = run(path, "1a2b3c4d")
    assert result.returncode != 0
    assert "exactly one" in result.stderr
    assert path.read_text(encoding="utf-8") == text


def test_a_missing_file_is_refused(tmp_path):
    result = run(tmp_path / "pyproject.toml", "1a2b3c4d")
    assert result.returncode != 0
    assert "missing" in result.stderr


def test_wrong_arguments_print_usage(pyproject):
    result = subprocess.run(["sh", str(SCRIPT), str(pyproject)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 2
    assert "usage:" in result.stderr


def test_the_repository_pyproject_has_the_one_line_the_script_needs(tmp_path):
    """The script's contract is with this file; a reformat would break every
    next-release build, so it is checked here rather than in the registry."""
    copy = tmp_path / "pyproject.toml"
    shutil.copy(REPO_ROOT / "pyproject.toml", copy)
    result = run(copy, "1a2b3c4d")
    assert result.returncode == 0, result.stderr


def test_the_script_is_executable_posix_sh():
    """It runs in python:3.12-slim and the session image's build, which promise no bash."""
    assert os.access(SCRIPT, os.X_OK)
    assert SCRIPT.read_text(encoding="utf-8").startswith("#!/bin/sh\n")
    shell = shutil.which("dash") or shutil.which("sh")
    result = subprocess.run([shell, "-n", str(SCRIPT)], capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
