"""Keep file-default provenance across the platform's launcher boundary."""

import hashlib
import json
import os
from collections.abc import Iterable, Mapping, MutableMapping
from pathlib import Path
from typing import Optional

from dotenv import dotenv_values

from lmer_cli.util import get_bool_env


DEFAULT_SOURCES_ENV = "LMER_PLATFORM_ENV_DEFAULTS"
CONTAINER_ENV_MARKER = Path("/etc/container-environment")


def is_in_container(
    *,
    env: Optional[Mapping[str, str]] = None,
    marker: Optional[Path] = None,
) -> bool:
    """Return True when executing inside an ``lmer`` container session."""
    env_map = os.environ if env is None else env
    if env_map.get("CLAUDE_CONTAINER", "").strip().lower() == "true":
        return True
    marker_path = CONTAINER_ENV_MARKER if marker is None else marker
    return marker_path.exists()


def host_env_fallback(
    keys: Iterable[str],
    *,
    state_dir: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    container_marker: Optional[Path] = None,
) -> dict[str, tuple[str, Path]]:
    """Read scoped fallback values from ``~/.lmer/.env`` in host mode only.

    Never mutates ``os.environ``, never overrides an already-exported variable
    (including an explicit empty string), and returns ``{}`` inside containers
    or when ``LMER_ENV_ISOLATED`` is truthy.
    """
    env_map = os.environ if env is None else env
    if is_in_container(env=env_map, marker=container_marker):
        return {}
    # Same parser as the launcher, so LMER_ENV_ISOLATED means one thing everywhere.
    if get_bool_env("LMER_ENV_ISOLATED", False, env=env_map):
        return {}

    wanted = [k for k in keys if k not in env_map]
    if not wanted:
        return {}

    if state_dir is None:
        # Deliberately no environment override: the state dir is runtime's
        # (see docs/PLATFORM-CONTAINER.md, "Why there is no state-dir
        # environment variable"). Tests pass ``state_dir=``.
        # deferred: cycle — runtime imports env_sources at module load
        from lmer_cli import runtime

        state_dir = runtime.lmer_state_dir()
    env_file = state_dir / ".env"
    if not env_file.is_file():
        return {}

    parsed = dotenv_values(dotenv_path=str(env_file))
    found: dict[str, tuple[str, Path]] = {}
    for key in wanted:
        val = parsed.get(key)
        if val is not None:
            found[key] = (val, env_file)
    return found


def host_env_fallback_prefixed(
    prefixes: Iterable[str],
    *,
    state_dir: Optional[Path] = None,
    env: Optional[Mapping[str, str]] = None,
    container_marker: Optional[Path] = None,
) -> dict[str, tuple[str, Path]]:
    """Like :func:`host_env_fallback`, for every file key starting with one of
    *prefixes* (the forge CLIs' ``GITLAB_*`` / ``GITHUB_*`` / ``GH_TOKEN*``)."""
    prefixes = tuple(prefixes)
    env_map = os.environ if env is None else env
    if state_dir is None:
        # deferred: cycle — runtime imports env_sources at module load
        from lmer_cli import runtime

        state_dir = runtime.lmer_state_dir()
    env_file = state_dir / ".env"
    if not env_file.is_file():
        return {}
    try:
        names = [k for k in dotenv_values(dotenv_path=str(env_file)) if k.startswith(prefixes)]
    except OSError:
        return {}
    if not names:
        return {}
    return host_env_fallback(
        names, state_dir=state_dir, env=env_map, container_marker=container_marker
    )


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def _sources(env: Mapping[str, str]) -> dict[str, str]:
    try:
        payload = json.loads(env.get(DEFAULT_SOURCES_ENV, "{}"))
    except ValueError:
        return {}
    if not isinstance(payload, dict):
        return {}
    return {
        key: entry[0] for key, entry in payload.items()
        if key != DEFAULT_SOURCES_ENV and key in env
        and isinstance(entry, list) and len(entry) == 2
        and all(isinstance(value, str) for value in entry)
        and entry[1] == _digest(env[key])
    }


def _write_sources(env: MutableMapping[str, str], sources: dict[str, str]) -> None:
    if sources:
        # Fingerprints detect later replacements without duplicating secret values.
        env[DEFAULT_SOURCES_ENV] = json.dumps({
            key: [source, _digest(env[key])] for key, source in sources.items()
            if key != DEFAULT_SOURCES_ENV and key in env
        })
    else:
        env.pop(DEFAULT_SOURCES_ENV, None)


def remember_env_defaults(sources: dict[str, str]) -> None:
    """Record only values the daemon's default loader actually supplied."""
    _write_sources(os.environ, {**_sources(os.environ), **sources})


def env_with_overrides(overrides: dict[str, str]) -> dict[str, str]:
    """Inherit defaults while protecting every invocation-owned key."""
    defaults = _sources(os.environ)
    env = {**os.environ, **overrides}
    # Ownership matters even when an invocation sets the same value as a default.
    _write_sources(env, {key: source for key, source in defaults.items() if key not in overrides})
    return env


def consume_env_defaults() -> dict[str, str]:
    """Recover source labels once, without forwarding the carrier into containers."""
    sources = _sources(os.environ)
    os.environ.pop(DEFAULT_SOURCES_ENV, None)
    return sources


def drop_env_file_defaults(
    sources: MutableMapping[str, str],
    names: Iterable[str],
    env: MutableMapping[str, str] | None = None,
) -> None:
    """Forget file-supplied defaults for *names* so a fresh ``.env`` load can
    re-supply them.

    ``lmer platform`` seeds its own environment from ``.env`` once at startup
    and records which keys that supplied; a child inherits the snapshot and its
    first-wins ``.env`` seeding then keeps the launch-time value, so editing the
    file has no effect until a restart (#467). Dropping the key here — before
    the child's early ``.env`` load — lets the file as it is *now* decide. Only
    defaults recorded from a file are dropped: a value that was exported in the
    environment was never recorded, so it keeps its documented precedence.
    """
    target = os.environ if env is None else env
    for name in names:
        if name in sources:
            target.pop(name, None)
            sources.pop(name, None)


def current_env_value(
    name: str,
    candidates: "Iterable[tuple[str, os.PathLike]]",
) -> str | None:
    """*name*'s value as a fresh spawn would see it, without touching the env.

    The read-only counterpart of :func:`drop_env_file_defaults` followed by a
    first-wins ``.env`` load, for code that decides in the platform daemon
    itself before a child exists (the spawn-time push allow-list check, #196).
    A value the daemon's loader took from a ``.env`` file at startup is
    re-read from *candidates* (highest priority first) as they are now; an
    exported value — never recorded as a file default — is returned as is.
    ``None`` when neither the environment nor any file sets it.
    """
    if name not in _sources(os.environ):
        return os.environ.get(name)
    for _location, env_file in candidates:
        try:
            if not os.path.isfile(env_file):
                continue
            value = dotenv_values(dotenv_path=str(env_file)).get(name)
        except OSError:
            continue
        if value is not None:
            return value
    return None
