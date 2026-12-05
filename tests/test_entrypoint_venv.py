"""A venv is only activated if its interpreter actually runs here (#655).

A host checkout bind-mounted into the session brings its own ``.venv``, whose
``bin/python3`` symlinks to an interpreter path that need not exist in the
container. Activating it would put the venv's console scripts (``pytest``,
``pip``) first on ``PATH``, where they fail with "bad interpreter", so the
entrypoint and ``~/.bashrc`` both go through ``Ctl/container/venv-guard.sh``.

The shipped helper is sourced and executed, and the ``~/.bashrc`` line is taken
from the ``Containerfile``, so these tests exercise the real scripts rather
than a re-implementation.
"""
import os
import re
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).parent.parent
ENTRYPOINT = REPO_ROOT / "Ctl" / "container" / "entrypoint.sh"
GUARD = REPO_ROOT / "Ctl" / "container" / "venv-guard.sh"
CONTAINERFILE = REPO_ROOT / "Containerfile"
BAKED_GUARD = "/home/developer/venv-guard.sh"


def _run_guard(body: str) -> subprocess.CompletedProcess:
    script = f'. "{GUARD}"\n{body}'
    return subprocess.run(
        ["bash", "-c", script], capture_output=True, text=True, timeout=30
    )


def _make_venv(path: Path, interpreter: Path | None) -> Path:
    """A minimal venv: ``activate`` plus ``python3`` and a ``pytest`` script.

    ``interpreter=None`` builds a host venv: ``python3`` points at an
    interpreter absent here, and ``pytest`` carries that host shebang.
    """
    (path / "bin").mkdir(parents=True)
    (path / "bin" / "activate").write_text(
        f'export VIRTUAL_ENV="{path}"\nexport PATH="{path}/bin:$PATH"\n'
    )
    python3 = path / "bin" / "python3"
    target = interpreter or Path("/nonexistent/host/python3.13")
    python3.symlink_to(target)
    pytest_script = path / "bin" / "pytest"
    pytest_script.write_text(f"#!{python3}\nprint('venv pytest')\n")
    pytest_script.chmod(0o755)
    return path


def _bashrc_venv_line() -> str:
    """The line the Containerfile appends to ~/.bashrc to activate a venv."""
    lines = [
        m.group(1)
        for m in re.finditer(r"echo '([^']*)' >> ~/\.bashrc", CONTAINERFILE.read_text())
        if "venv" in m.group(1) and not m.group(1).startswith("#")
    ]
    assert len(lines) == 1, f"expected one venv line in ~/.bashrc, got {lines}"
    return lines[0]


def test_a_working_venv_is_activated(tmp_path):
    venv = _make_venv(tmp_path / "good", Path(sys.executable))
    result = _run_guard(f'lmer_activate_venv "{venv}" && echo "PATH=$PATH"\n')
    assert result.returncode == 0, result.stderr
    assert "Activated" in result.stdout
    assert f"PATH={venv}/bin:" in result.stdout


def test_a_host_venv_with_a_missing_interpreter_is_refused(tmp_path):
    venv = _make_venv(tmp_path / "host", None)
    result = _run_guard(
        f'lmer_activate_venv "{venv}" || echo REFUSED\n'
        'echo "PATH=$PATH"\necho "VIRTUAL_ENV=${VIRTUAL_ENV:-}"\n'
    )
    assert "REFUSED" in result.stdout
    assert "Activated" not in result.stdout
    assert "does not run in this container" in result.stdout
    path_line = next(line for line in result.stdout.splitlines() if line.startswith("PATH="))
    assert f"{venv}/bin" not in path_line
    assert f"VIRTUAL_ENV={venv}" not in result.stdout


def test_a_venv_whose_interpreter_cannot_run_is_refused(tmp_path):
    """`-x` is not enough: a shebang pointing nowhere must also be refused."""
    venv = _make_venv(tmp_path / "broken", None)
    broken = venv / "bin" / "python3"
    broken.unlink()
    broken.write_text("#!/nonexistent/interpreter\n")
    broken.chmod(0o755)
    result = _run_guard(f'lmer_venv_usable "{venv}" || echo UNUSABLE\n')
    assert "UNUSABLE" in result.stdout


def test_a_system_python_venv_built_at_another_path_is_refused(tmp_path):
    """A host venv made from a system python: python3 resolves here too, but
    activate records the host path it was built at (!451 review)."""
    venv = _make_venv(tmp_path / "syshost", Path(sys.executable))
    (venv / "bin" / "activate").write_text(
        "VIRTUAL_ENV='/nonexistent/home/user/proj/.venv'\n"
        'export PATH="$VIRTUAL_ENV/bin:$PATH"\n'
    )
    result = _run_guard(
        f'lmer_activate_venv "{venv}" || echo REFUSED\necho "PATH=$PATH"\n'
    )
    assert "REFUSED" in result.stdout
    assert "Activated" not in result.stdout
    assert "built at /nonexistent/home/user/proj/.venv, not here" in result.stdout
    path_line = next(line for line in result.stdout.splitlines() if line.startswith("PATH="))
    assert "/nonexistent/home/user/proj/.venv/bin" not in path_line


def test_an_unrelated_script_with_a_missing_interpreter_does_not_refuse_the_venv(tmp_path):
    """Script first lines say nothing about where the venv was built: a tool
    whose interpreter is not installed here leaves python3 working (!451 review)."""
    venv = _make_venv(tmp_path / "tcl", Path(sys.executable))
    (venv / "bin" / "tool").write_text("#!/nonexistent/tclsh\nputs ok\n")
    (venv / "bin" / "tool").chmod(0o755)
    result = _run_guard(f'lmer_venv_usable "{venv}" && echo USABLE\n')
    assert "USABLE" in result.stdout


def test_a_venv_reached_through_a_symlink_is_not_a_relocation(tmp_path):
    venv = _make_venv(tmp_path / "real", Path(sys.executable))
    link = tmp_path / "link"
    link.symlink_to(venv)
    result = _run_guard(f'lmer_venv_usable "{link}" && echo USABLE\n')
    assert "USABLE" in result.stdout


def test_a_venv_that_computes_its_path_is_judged_by_its_interpreter(tmp_path):
    """`uv venv --relocatable` records no literal path, so there is nothing to
    compare; its python3 working is enough."""
    venv = _make_venv(tmp_path / "reloc", Path(sys.executable))
    (venv / "bin" / "activate").write_text(
        "VIRTUAL_ENV=''\"$(dirname -- \"$(dirname -- \"$(realpath -- \"$SCRIPT_PATH\")\")\")\"''\n"
    )
    result = _run_guard(
        f'lmer_venv_recorded_path "{venv}" || echo NONE\n'
        f'lmer_venv_usable "{venv}" && echo USABLE\n'
    )
    assert result.stdout.split() == ["NONE", "USABLE"]


def test_a_real_venv_is_usable_where_built_and_refused_once_moved(tmp_path):
    """The stdlib venv module's own activate, not a fixture: built in a path
    with a space, then moved, as a bind-mounted host venv appears."""
    built = tmp_path / "sp ace" / ".venv"
    subprocess.run(
        [sys.executable, "-m", "venv", "--without-pip", str(built)],
        check=True, capture_output=True, timeout=120,
    )
    before = _run_guard(f'lmer_venv_usable "{built}" && echo USABLE\n')
    assert "USABLE" in before.stdout, before.stderr

    moved = tmp_path / "mounted" / ".venv"
    moved.parent.mkdir()
    os.rename(built, moved)
    after = _run_guard(f'lmer_activate_venv "{moved}" || echo REFUSED\n')
    assert "REFUSED" in after.stdout
    assert f"built at {built}, not here" in after.stdout


def test_quiet_activation_prints_nothing(tmp_path):
    """~/.bashrc output would land in every --exec command's stdout."""
    good = _make_venv(tmp_path / "good", Path(sys.executable))
    host = _make_venv(tmp_path / "host", None)
    result = _run_guard(
        f'lmer_activate_venv --quiet "{good}"\n'
        f'lmer_activate_venv --quiet "{host}" || true\n'
    )
    assert result.stdout == ""
    assert result.stderr == ""


def test_the_workspace_venv_prefers_dot_venv(tmp_path):
    _make_venv(tmp_path / ".venv", Path(sys.executable))
    _make_venv(tmp_path / "venv", Path(sys.executable))
    result = _run_guard(
        f'lmer_activate_workspace_venv "{tmp_path}" && echo "VIRTUAL_ENV=$VIRTUAL_ENV"\n'
    )
    assert f"VIRTUAL_ENV={tmp_path}/.venv" in result.stdout


def test_no_workspace_venv_is_a_quiet_no_op(tmp_path):
    result = _run_guard(f'lmer_activate_workspace_venv "{tmp_path}" || echo NONE\n')
    assert result.stdout.strip() == "NONE"


def test_a_login_shell_does_not_reactivate_a_refused_workspace_venv(tmp_path):
    """The reviewer's repro on !451: the bash -lc that runs every --exec command.

    ~/.bash_profile sources ~/.bashrc, which used to source the workspace venv
    with no probe, so a host venv the entrypoint refused came back and its
    `pytest` failed with "bad interpreter".
    """
    workspace = tmp_path / "ws"
    venv = _make_venv(workspace / ".venv", None)
    home = tmp_path / "home"
    home.mkdir()
    line = _bashrc_venv_line()
    assert BAKED_GUARD in line
    assert "lmer_activate_workspace_venv --quiet" in line
    # Point the baked paths at this checkout and this test's workspace.
    line = line.replace(BAKED_GUARD, str(GUARD)).replace(
        "lmer_activate_workspace_venv --quiet",
        f'lmer_activate_workspace_venv --quiet "{workspace}"',
    )
    (home / ".bashrc").write_text(line + "\n")
    (home / ".bash_profile").write_text("[ -f ~/.bashrc ] && . ~/.bashrc\n")
    env = {
        "HOME": str(home),
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
    }
    result = subprocess.run(
        ["bash", "-lc", 'echo "VIRTUAL_ENV=${VIRTUAL_ENV:-}"; echo "PATH=$PATH"'],
        capture_output=True, text=True, timeout=30, env=env,
    )
    assert result.returncode == 0, result.stderr
    assert f"VIRTUAL_ENV={venv}" not in result.stdout
    path_line = next(line for line in result.stdout.splitlines() if line.startswith("PATH="))
    assert f"{venv}/bin" not in path_line
    # Nothing from the guard leaks into the command's output.
    assert "Ignoring" not in result.stdout + result.stderr


def test_every_venv_activation_goes_through_the_guard():
    """The guard is only useful if no path activates a venv around it."""
    entrypoint = ENTRYPOINT.read_text()
    assert f". {BAKED_GUARD}" in entrypoint
    assert "lmer_activate_venv /Agents/global/.venv" in entrypoint
    assert "lmer_activate_workspace_venv" in entrypoint
    containerfile = CONTAINERFILE.read_text()
    assert (
        "COPY --chown=developer:developer Ctl/container/venv-guard.sh "
        f"{BAKED_GUARD}"
    ) in containerfile
    for text in (entrypoint, containerfile):
        assert "source /workspace/.venv/bin/activate" not in text
        assert "source /workspace/venv/bin/activate" not in text
