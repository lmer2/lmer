"""
Shared GitLab token utilities.

Centralizes token lookup, SSH-to-HTTPS conversion, and token injection
so that both the host CLI (cli.py) and other modules use one implementation.

Note: container/clone_and_exec.py runs standalone inside the container and
cannot import from this package. It maintains its own copy of _get_gitlab_token
and the host-name helpers it uses. When updating token logic here, keep that
copy in sync; tests/test_host_token_names.py compares the two.
"""

import os
import re
import sys
from urllib.parse import urlparse

#: ``<prefix><sanitized host>``: a Maintainer read_api token the CI baseline
#: reads evidence with (#582). GitLab answers the pipeline-variables read 403
#: below Maintainer, and the run account should not need that role.
EVIDENCE_TOKEN_PREFIX = "LMER_CI_BASELINE_TOKEN_"

# clone_and_exec.is_remote_helper_url's pattern, kept in step with that copy
# like the other host helpers here (tests/test_local_work_repo_sources.py pins it).
_REMOTE_HELPER_URL = re.compile(r"^[A-Za-z][A-Za-z0-9+.-]*::")

#: Refusal notices already printed by :func:`_get_gitlab_token`. One session
#: credentials many URLs against the same host, so without this the same
#: diagnostic would repeat once per lookup.
_warned: set[str] = set()


def _warn_once(message: str) -> None:
    """Print ``message`` to stderr the first time it is seen in this process."""
    if message in _warned:
        return
    _warned.add(message)
    print(message, file=sys.stderr)


def _host_from_git_url(url: str) -> str | None:
    """Extract the lowercased host from a git URL, or None if unparseable.

    Handles ``https://host/path``, ``https://user:pass@host/path`` (the form
    LMER_WORK_REPO takes once the host CLI has injected a token) and the
    scp-like ``git@host:path``. Deliberately hand-rolled rather than urlparse:
    the container copy in clone_and_exec.py must behave identically.
    """
    url = (url or "").strip()
    if not url:
        return None
    # A local work repo (#726): the session's ext:: bridge, or file://.
    if _REMOTE_HELPER_URL.match(url) or url.lower().startswith("file:"):
        return None
    if "://" in url:
        authority = url.split("://", 1)[1].split("/", 1)[0]
    elif ":" in url:
        authority = url.split(":", 1)[0]
    else:
        return None
    if "@" in authority:
        authority = authority.rsplit("@", 1)[1]
    host = authority.split(":", 1)[0].strip().lower()
    return host or None


#: Key prefixes a forge CLI may read from ``~/.lmer/.env`` on the host (D5):
#: ``GITLAB_*``, ``GITHUB_*`` and ``GH_TOKEN*``. Nothing else (``LMER_*``
#: included) is ever taken from the file by these helpers.
HOST_ENV_FALLBACK_PREFIXES = ("GITLAB_", "GITHUB_", "GH_TOKEN")

#: ``None`` until a CLI boundary opts in with :func:`enable_host_env_fallback`;
#: then the scoped values parsed from the file, read once per process. Library
#: callers (the platform daemon's ``mr_activity``, the CI baseline) never opt
#: in, so for them every lookup is ``os.environ`` only (#467 model unchanged).
_host_env_fallback: dict[str, str] | None = None


def enable_host_env_fallback() -> None:
    """Opt this process into the scoped host ``~/.lmer/.env`` fallback (D5).

    Called only at the CLI boundary of ``lmer gitlab`` / ``lmer github``
    (``gitlab-review``, ``github-review``, ``gitlab pipeline``). Reads the file
    once; exported variables still win at lookup time, and containers or
    ``LMER_ENV_ISOLATED`` yield nothing. Calling it again re-reads the file.
    """
    global _host_env_fallback
    # deferred: import cost — keeps lmer_cli.tokens stdlib-only for library callers
    from lmer_cli import env_sources

    found = env_sources.host_env_fallback_prefixed(HOST_ENV_FALLBACK_PREFIXES)
    _host_env_fallback = {key: value for key, (value, _src) in found.items()}


def disable_host_env_fallback() -> None:
    """Undo :func:`enable_host_env_fallback` (tests, long-lived embedders)."""
    global _host_env_fallback
    _host_env_fallback = None


def _env_or_host_fallback(name: str) -> str | None:
    """Read *name* from ``os.environ``; on a forge CLI that opted in, fall back
    to its scoped ``~/.lmer/.env`` value (D5)."""
    if name in os.environ:
        return os.environ.get(name)
    if _host_env_fallback is None:
        return None
    return _host_env_fallback.get(name)


def _gitlab_token_issuing_host() -> str | None:
    """Host the generic ``GITLAB_TOKEN`` was issued for, or None if unknown.

    ``LMER_GITLAB_TOKEN_HOST`` names it explicitly; otherwise it defaults to
    the work-repo host, which is where a single-host setup's PAT comes from.
    """
    explicit = (_env_or_host_fallback("LMER_GITLAB_TOKEN_HOST") or "").strip()
    if explicit:
        return explicit.lower()
    return _host_from_git_url(_env_or_host_fallback("LMER_WORK_REPO") or "")


def _sanitize_hostname(host: str) -> str:
    """Sanitize a hostname into a valid environment variable suffix.

    Lowercases the hostname, then turns each hyphen into ``__`` and each dot
    into ``_``: 'git.example.com' -> 'git_example_com', 'git-example.com' ->
    'git__example_com'. A valid hostname holds no ``_`` and no empty label, so
    no two hosts share a suffix. The name selects which host a token is sent
    to, so a shared one would hand one host's token to a lookalike (#544).
    """
    return host.lower().replace("-", "__").replace(".", "_")


def _legacy_sanitize_hostname(host: str) -> str:
    """The pre-#544 suffix, where dots and hyphens both became ``_``.

    Kept only to recognise a variable still set under its old name.
    """
    return re.sub(r"[.\-]", "_", host.lower())


def _per_host_env(prefix: str, host: str) -> str | None:
    """Read ``<prefix><sanitized host>``, or None when it is unset or empty.

    A hyphenated host's old name is also the name of the host with dots in
    place of its hyphens, so a value found only there may belong to that
    other host. It is never used: the lookup reports it once and fails
    closed, naming the variable to rename it to.
    """
    name = prefix + _sanitize_hostname(host)
    value = _env_or_host_fallback(name)
    if value:
        return value
    legacy = prefix + _legacy_sanitize_hostname(host)
    if legacy != name and _env_or_host_fallback(legacy):
        _warn_once(
            f"⚠️  {legacy} not used for {host}: that name now means "
            f"{host.lower().replace('-', '.')} only — if it holds the token "
            f"for {host}, rename it to {name}"
        )
    return None


def _is_github_host(host: str) -> bool:
    """Return True for hosts that should consult GitHub-style token env vars.

    Covers public GitHub plus GitHub Enterprise Cloud subdomains. GitHub
    Enterprise Server can sit on any custom hostname and is not auto-detected;
    those users should set a per-host ``GITLAB_TOKEN_<sanitized_host>`` (the
    name is provider-agnostic in practice — see _get_gitlab_token).
    """
    if not host:
        return False
    h = host.lower()
    return h == "github.com" or h.endswith(".github.com") or h.endswith(".ghe.com")


def _get_gitlab_token(
    host: str, *, for_work_repo: bool = False, dedicated_env: str | None = None
) -> str | None:
    """
    Look up an API token for ``host`` from environment variables.

    Despite the historical name, this function supports both GitLab and
    GitHub hosts. Lookup order:

    0. ``dedicated_env`` — when given, the named env var is checked first
       (used by napkin/taskdef: ``LMER_NAPKIN_TOKEN`` / ``LMER_TASKDEF_TOKEN``).

    For work-repo lookups (``for_work_repo=True``), check next:
      1. ``LMER_WORK_REPO_TOKEN`` — provider-agnostic dedicated work-repo token
      2. ``GITLAB_TOKEN_worklog`` — deprecated; kept as fallback

    Then, for any lookup:
      3. ``GITLAB_TOKEN_{sanitized_host}`` — host-specific token (provider
         doesn't matter; the name is historical). A hyphenated host's
         pre-#544 name is refused, see :func:`_per_host_env`.
      4. For github.com / *.github.com / *.ghe.com: ``GH_TOKEN``, then
         ``GITHUB_TOKEN``
      5. ``GITLAB_TOKEN`` — generic fallback, but only for the host that
         issued it: ``LMER_GITLAB_TOKEN_HOST``, defaulting to the host in
         ``LMER_WORK_REPO``. Any other host (and any host at all when the
         issuing host is unknown) is refused with a one-time stderr notice,
         so a GitLab PAT is never sent to github.com or another third party
         (issue #161).

    Returns the token string, or ``None`` if nothing matches.
    """
    if dedicated_env:
        token = _env_or_host_fallback(dedicated_env)
        if token:
            return token

    if for_work_repo:
        token = _env_or_host_fallback("LMER_WORK_REPO_TOKEN")
        if token:
            return token
        token = _env_or_host_fallback("GITLAB_TOKEN_worklog")
        if token:
            return token

    suffix = _sanitize_hostname(host)
    token = _per_host_env("GITLAB_TOKEN_", host)
    if token:
        return token

    if _is_github_host(host):
        for var in ("GH_TOKEN", "GITHUB_TOKEN"):
            token = _env_or_host_fallback(var)
            if token:
                return token

    token = _env_or_host_fallback("GITLAB_TOKEN")
    if not token:
        return None
    issuing_host = _gitlab_token_issuing_host()
    if issuing_host is None:
        _warn_once(
            f"⚠️  GITLAB_TOKEN not used for {host}: issuing host unknown — "
            f"set LMER_GITLAB_TOKEN_HOST or GITLAB_TOKEN_{suffix}"
        )
        return None
    if issuing_host != (host or "").lower():
        _warn_once(
            f"⚠️  GITLAB_TOKEN not used for {host}: issued for {issuing_host} — "
            f"set GITLAB_TOKEN_{suffix} for this host"
        )
        return None
    return token


def _prefer_ssh() -> bool:
    """Check if SSH is preferred over token authentication."""
    return os.environ.get("REPO_AUTH_PREFER_SSH", "").lower() in ("1", "true", "yes")


def _convert_ssh_to_https_if_token_available(
    ssh_url: str, *, for_work_repo: bool = False, dedicated_env: str | None = None
) -> str:
    """
    Convert an SSH git URL to HTTPS with token auth if a token is available.

    Args:
        ssh_url: Git URL in SSH format (e.g., 'git@gitlab.example.com:group/project')
        for_work_repo: If True, check _worklog suffix first for token lookup
        dedicated_env: If given, the named env var is checked first for the token
            (used by napkin/taskdef: ``LMER_NAPKIN_TOKEN`` / ``LMER_TASKDEF_TOKEN``)

    Returns:
        HTTPS URL with token if available, otherwise original SSH URL.
        If REPO_AUTH_PREFER_SSH is set, always returns original SSH URL.
    """
    if not ssh_url or not ssh_url.startswith("git@"):
        return ssh_url

    # If SSH is preferred, skip token conversion
    if _prefer_ssh():
        return ssh_url

    # Parse SSH URL: git@host:path
    try:
        # Split on @ and then on :
        after_at = ssh_url[4:]  # Remove 'git@'
        if ':' not in after_at:
            return ssh_url
        host, path = after_at.split(':', 1)

        # Check if we have a token for this host
        token = _get_gitlab_token(host, for_work_repo=for_work_repo, dedicated_env=dedicated_env)
        if token:
            # Ensure path ends with .git
            if not path.endswith('.git'):
                path = f"{path}.git"
            return f"https://oauth2:{token}@{host}/{path}"

        return ssh_url
    except Exception:
        return ssh_url


def _inject_gitlab_token_if_available(url: str, *, dedicated_env: str | None = None) -> str:
    """
    Inject GitLab token into HTTPS URL if available and not already present.

    Works with both plain HTTPS URLs and SSH URLs:
    - HTTPS: https://gitlab.example.com/group/project.git -> https://oauth2:TOKEN@gitlab.example.com/group/project.git
    - SSH: git@gitlab.example.com:group/project -> https://oauth2:TOKEN@gitlab.example.com/group/project.git

    The token is consumed on the host and baked into the returned URL, so the
    URL is cloneable as-is inside the container (where the standalone clone
    script has no token argument). This is the single credentialing helper used
    for the target repo and the optional napkin/taskdef repos alike.

    Args:
        url: Git URL in HTTPS or SSH format
        dedicated_env: If given, the named env var is checked first for the token
            (used by napkin/taskdef: ``LMER_NAPKIN_TOKEN`` / ``LMER_TASKDEF_TOKEN``),
            falling back to the standard host-based lookup.

    Returns:
        URL with token injected if available, otherwise original URL
    """
    if not url:
        return url

    # Handle SSH URLs by converting to HTTPS with token
    if url.startswith("git@"):
        return _convert_ssh_to_https_if_token_available(url, dedicated_env=dedicated_env)

    # Only process HTTPS URLs
    if not url.startswith("https://"):
        return url

    try:
        parsed = urlparse(url)

        # Don't inject if credentials already present
        if parsed.username or parsed.password:
            return url

        # Check if we have a token for this host
        token = _get_gitlab_token(parsed.hostname, dedicated_env=dedicated_env)
        if not token:
            return url

        # Rebuild URL with token
        # Ensure path ends with .git
        path = parsed.path
        if not path.endswith('.git'):
            path = f"{path}.git"

        return f"https://oauth2:{token}@{parsed.hostname}{path}"
    except Exception:
        return url
