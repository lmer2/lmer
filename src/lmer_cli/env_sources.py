"""Keep file-default provenance across the platform's launcher boundary."""

import hashlib
import json
import os
from collections.abc import Iterable, Mapping, MutableMapping

from dotenv import dotenv_values


DEFAULT_SOURCES_ENV = "LMER_PLATFORM_ENV_DEFAULTS"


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
