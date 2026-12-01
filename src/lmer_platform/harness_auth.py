"""Browser click-auth flows for agent harnesses hosted by the platform.

Runs interactive harness sign-in (supporting Google Antigravity ``agy``, Claude
Code ``claude``, and OpenAI Codex ``codex``) inside a short-lived ephemeral
Podman container backed by the harness's own runtime OCI addon overlay(s) and a
per-flow temporary home directory. The platform extracts the provider's sign-in
URL (and optional device user code) for the Web UI, feeds an optional OOB
authorization code back into the PTY when needed, and persists the resulting
token atomically under ``~/.lmer/harness-auth/<harness>/`` with owner-only
(``0600``) permissions.

Nothing in this module ever logs, caches in errors, or returns OAuth tokens,
refresh tokens, API keys, or authorization codes.
"""

from __future__ import annotations

import base64
import contextlib
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import logging
import os
import pty
import re
import secrets
import select
import shutil
import struct
import subprocess
import tempfile
import termios
import threading
import time
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import parse_qs, urlsplit

from lmer_cli.addons import ADDONS_MOUNT_ROOT, ensure_addons, resolve_addons
from lmer_cli.build import image_exists, resolve_image_tag, resolve_variant
from lmer_cli.container.clone_and_exec import _scrub_credentials
from lmer_cli.runtime import (
    DETACH_KEYS,
    LABEL_LAUNCHER,
    LABEL_MANAGED,
    _is_selinux_enforcing,
    ambient_container_user,
    detect_runtime,
    keep_id_applies,
    repo_root_path,
)
from lmer_cli.util import get_bool_env

from . import store

logger = logging.getLogger("lmer_platform.harness_auth")

#: Maximum lifetime of a single interactive login flow before auto-expiry.
FLOW_TTL_SECONDS = 300.0
#: Maximum wait for ``agy`` to emit a sign-in URL during ``start_flow``.
URL_WAIT_TIMEOUT_SECONDS = 15.0
VALID_MODES = ("auto", "loopback", "oob")
MAX_CODE_LEN = 4096
_MAX_RETAINED_FLOWS = 32
_POLL_INTERVAL_SECONDS = 0.2
_FLOW_STATES_ACTIVE = ("starting", "awaiting_auth", "exchanging")

_OSC_RE = re.compile(r"\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)")
_CSI_RE = re.compile(r"\x1b\[[0-9;?]*[ -/]*[@-~]")
_ESC_RE = re.compile(r"\x1b[@-Z\\-_]")
_OSC8_URL_RE = re.compile(
    r"\x1b\]8;[^;\x07\x1b]*;(https://accounts\.google\.com/o/oauth2/[^\x07\x1b]+)(?:\x07|\x1b\\)"
)
_OSC8_ANY_URL_RE = re.compile(
    r"\x1b\]8;[^;\x07\x1b]*;(https://[^\x07\x1b]+)(?:\x07|\x1b\\)"
)
_PLAIN_GOOGLE_URL_RE = re.compile(
    r"https://accounts\.google\.com/o/oauth2/auth\?[^\s\x07\x1b]+"
)
_PLAIN_CLAUDE_URL_RE = re.compile(
    r"(https://(?:claude\.ai|console\.anthropic\.com|platform\.claude\.com)/oauth/[^\s\x07\x1b]+)(?=\s|Paste code)"
)
_PLAIN_CODEX_URL_RE = re.compile(
    r"(https://auth\.openai\.com/(?:oauth/[^\s\x07\x1b]+(?=\s)|codex/device\b))"
)
_DEVICE_CODE_ANCHOR_RE = re.compile(r"(?:one-time code|codex/device)", re.IGNORECASE)
_DEVICE_CODE_TOKEN_RE = re.compile(r"(?<![A-Z0-9-])([A-Z0-9]{4,5}-[A-Z0-9]{4,5})(?![A-Z0-9-])")
_GOT_ERROR_RE = re.compile(r"Got an error:\s*([^\r\n]+)")
_CLI_ERROR_RE = re.compile(r"(?:^|\n)\s*Error:\s*([^\r\n]+)")
_ADDR_IN_USE_RE = re.compile(r"[^\r\n]*Address already in use[^\r\n]*", re.IGNORECASE)


class HarnessAuthError(Exception):
    """Structured error mapped to an HTTP status and machine code."""

    def __init__(self, status: int, code: str, message: str):
        self.status = status
        self.code = code
        super().__init__(message)


@dataclass(frozen=True)
class HarnessAuthProvider:
    """Declarative description of one harness's interactive login flow."""

    name: str
    label: str
    provider_label: str
    login_label: str
    addon_name: str
    token_rel_path: str
    extra_auth_files: tuple[tuple[str, int], ...] = ()
    quit_bytes: Optional[bytes] = None


PROVIDERS: dict[str, HarnessAuthProvider] = {
    "agy": HarnessAuthProvider(
        name="agy",
        label="Google Antigravity (agy)",
        provider_label="Google",
        login_label="Login with Google",
        addon_name="agy",
        token_rel_path=".gemini/antigravity-cli/antigravity-oauth-token",
        extra_auth_files=(
            (".gemini/antigravity-cli/jetski_state.pbtxt", 0o600),
            (".config/antigravity/credential-user-scope", 0o600),
            (".gemini/antigravity-cli/installation_id", 0o644),
        ),
        quit_bytes=b"/quit\r",
    ),
    "claude": HarnessAuthProvider(
        name="claude",
        label="Claude Code (claude)",
        provider_label="Anthropic",
        login_label="Login with Anthropic",
        addon_name="claude",
        token_rel_path=".claude/.credentials.json",
        extra_auth_files=((".claude.json", 0o600),),
        quit_bytes=None,
    ),
    "codex": HarnessAuthProvider(
        name="codex",
        label="OpenAI Codex (codex)",
        provider_label="OpenAI",
        login_label="Login with OpenAI",
        addon_name="codex",
        token_rel_path=".codex/auth.json",
        extra_auth_files=(),
        quit_bytes=None,
    ),
}


def auth_root() -> Path:
    """Return the platform-managed harness credential directory root."""
    if store.PLATFORM_DIR is not None:
        return Path(store.PLATFORM_DIR).parent / "harness-auth"
    return Path.home() / ".lmer" / "harness-auth"


def harness_store_dir(harness_name: str) -> Path:
    """Return the credential directory for validated *harness_name*."""
    if harness_name not in PROVIDERS:
        known = ", ".join(sorted(PROVIDERS))
        raise HarnessAuthError(
            404,
            "unknown_harness",
            f"Interactive platform login is not configured for {harness_name!r} (available: {known}).",
        )
    return auth_root() / store.path_component(harness_name)


def staging_root() -> Path:
    """Return the directory holding ephemeral per-flow staging homes."""
    return auth_root() / ".staging"


def _ensure_private_dir(path: Path, stop_at: Optional[Path] = None) -> Path:
    """Create *path* with owner-only permissions up to *stop_at* (or *auth_root()*)."""
    root = stop_at if stop_at is not None else auth_root()
    missing: list[Path] = []
    cur = path
    while True:
        if not cur.exists():
            missing.append(cur)
        if cur == root or cur.parent == cur:
            break
        cur = cur.parent
    path.mkdir(parents=True, exist_ok=True, mode=store.STATE_DIR_MODE)
    for d in reversed(missing):
        with contextlib.suppress(OSError):
            os.chmod(d, store.STATE_DIR_MODE)
    if path.exists():
        with contextlib.suppress(OSError):
            os.chmod(path, store.STATE_DIR_MODE)
    return path


def _atomic_write_bytes(dst: Path, data: bytes, mode: int, *, stop_at: Path) -> None:
    """Atomically write *data* to *dst* with explicit *mode*."""
    _ensure_private_dir(dst.parent, stop_at=stop_at)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{dst.name}.", dir=str(dst.parent))
    tmp_path = Path(tmp_name)
    try:
        try:
            with os.fdopen(fd, "wb") as handle:
                handle.write(data)
        except BaseException:
            with contextlib.suppress(OSError):
                os.close(fd)
            raise
        os.chmod(tmp_path, mode)
        os.replace(tmp_path, dst)
    except BaseException:
        with contextlib.suppress(OSError):
            tmp_path.unlink(missing_ok=True)
        raise


def _strip_ansi(text: str) -> str:
    """Remove OSC, CSI, and single-character ANSI escape sequences."""
    without_osc = _OSC_RE.sub("", text)
    without_csi = _CSI_RE.sub("", without_osc)
    return _ESC_RE.sub("", without_csi)


def _is_valid_google_oauth_url(url: str) -> bool:
    """Accept only HTTPS Google OAuth endpoints."""
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    return (
        parts.scheme == "https"
        and (parts.hostname or "").lower() == "accounts.google.com"
        and parts.path.startswith("/o/oauth2/")
    )


def _is_valid_auth_url(harness_name: str, url: str) -> bool:
    """Validate an extracted OAuth / device-auth URL against *harness_name*'s allowlist."""
    if harness_name == "agy":
        return _is_valid_google_oauth_url(url)
    try:
        parts = urlsplit(url)
    except ValueError:
        return False
    if parts.scheme != "https":
        return False
    host = (parts.hostname or "").lower()
    if harness_name == "claude":
        return host in {
            "claude.ai",
            "console.anthropic.com",
            "platform.claude.com",
        } and parts.path.startswith("/oauth/")
    if harness_name == "codex":
        return host == "auth.openai.com" and (
            parts.path.startswith("/oauth/") or parts.path.rstrip("/") == "/codex/device"
        )
    return False


def _is_loopback_redirect(redirect_uri: str) -> bool:
    """Whether an OAuth ``redirect_uri`` points to localhost loopback."""
    try:
        parts = urlsplit(redirect_uri)
    except ValueError:
        return False
    return parts.scheme == "http" and (parts.hostname or "").lower() in (
        "localhost",
        "127.0.0.1",
        "::1",
    )


def _extract_auth_url(raw_text: str, stripped_text: str) -> Optional[str]:
    """Extract and validate a Google OAuth URL from PTY output."""
    match = _OSC8_URL_RE.search(raw_text)
    if match:
        candidate = match.group(1).strip()
        if _is_valid_google_oauth_url(candidate):
            return candidate
    # Wait for the terminating BEL/ST if an OSC-8 hyperlink is mid-chunk so a
    # partial URL is never matched by the plain-URL fallback.
    last_osc = raw_text.rfind("\x1b]8;")
    if last_osc != -1:
        tail = raw_text[last_osc:]
        if "\x07" not in tail and "\x1b\\" not in tail:
            return None
    plain = _PLAIN_GOOGLE_URL_RE.search(stripped_text)
    if plain:
        candidate = plain.group(0).strip()
        # Output that stops exactly where the match stops may be a URL cut at a
        # PTY chunk boundary. Wait for whatever follows it (a newline, or an
        # escape sequence the stripped text does not show): a truncated match
        # would be final, since ``auth_url`` is assigned once.
        if raw_text.endswith(candidate):
            return None
        if _is_valid_google_oauth_url(candidate):
            return candidate
    return None


def _extract_provider_auth_url(
    provider: HarnessAuthProvider, raw_text: str, stripped_text: str
) -> Optional[str]:
    """Extract and validate a sign-in URL for *provider* from PTY output."""
    if provider.name == "agy":
        return _extract_auth_url(raw_text, stripped_text)
    for match in _OSC8_ANY_URL_RE.finditer(raw_text):
        candidate = match.group(1).strip()
        if _is_valid_auth_url(provider.name, candidate):
            return candidate
    last_osc = raw_text.rfind("\x1b]8;")
    if last_osc != -1:
        tail = raw_text[last_osc:]
        if "\x07" not in tail and "\x1b\\" not in tail:
            return None
    pattern = _PLAIN_CLAUDE_URL_RE if provider.name == "claude" else _PLAIN_CODEX_URL_RE
    for match in pattern.finditer(stripped_text):
        candidate = match.group(1).strip()
        if _is_valid_auth_url(provider.name, candidate):
            return candidate
    return None


def _extract_device_user_code(
    provider: HarnessAuthProvider, stripped_text: str
) -> Optional[str]:
    """Extract the one-time device user code shown during Codex device auth."""
    if provider.name != "codex":
        return None
    anchor = _DEVICE_CODE_ANCHOR_RE.search(stripped_text)
    if anchor is None:
        return None
    tail = stripped_text[anchor.end():]
    match = _DEVICE_CODE_TOKEN_RE.search(tail)
    return match.group(1) if match else None


def _needs_code_for_url(auth_url: str) -> bool:
    """Determine whether *auth_url* requires pasting an OOB code back."""
    try:
        query = parse_qs(urlsplit(auth_url).query)
    except ValueError:
        return True
    redirect_uri = (query.get("redirect_uri") or [""])[0]
    if not redirect_uri:
        return True
    return not _is_loopback_redirect(redirect_uri)


def _decode_jwt_email(token: object) -> Optional[str]:
    """Extract a non-secret email claim from a JWT payload without logging tokens."""
    if not isinstance(token, str):
        return None
    parts = token.split(".")
    if len(parts) < 2 or not parts[1]:
        return None
    payload_b64 = parts[1]
    payload_b64 += "=" * (-len(payload_b64) % 4)
    try:
        decoded = base64.urlsafe_b64decode(payload_b64.encode("ascii"))
        data = json.loads(decoded.decode("utf-8"))
    except (ValueError, UnicodeDecodeError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    email = data.get("email")
    return email.strip() if isinstance(email, str) and email.strip() else None


def _read_agy_token_meta(path: Path) -> Optional[dict]:
    """Read non-secret metadata from an ``antigravity-oauth-token`` file.

    Returns ``None`` if the file is missing, unreadable, malformed JSON, or
    carries no non-empty ``token`` field. Never returns the token itself.
    """
    try:
        raw = path.read_text(encoding="utf-8")
        data = json.loads(raw)
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    token_val = data.get("token")
    has_token = (isinstance(token_val, str) and bool(token_val.strip())) or (
        isinstance(token_val, dict) and bool(token_val)
    )
    if not has_token:
        return None
    email_raw = data.get("id_token_email")
    email = email_raw.strip() if isinstance(email_raw, str) and email_raw.strip() else None
    method_raw = data.get("auth_method")
    auth_method = (
        method_raw.strip() if isinstance(method_raw, str) and method_raw.strip() else "oauth"
    )
    return {"email": email, "auth_method": auth_method}


def _read_claude_token_meta(
    token_path: Path, claude_json_path: Optional[Path] = None
) -> Optional[dict]:
    """Read non-secret metadata from Claude's ``.credentials.json`` and ``.claude.json``."""
    try:
        data = json.loads(token_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    oauth = data.get("claudeAiOauth")
    if not isinstance(oauth, dict):
        return None
    access = oauth.get("accessToken")
    refresh = oauth.get("refreshToken")
    has_token = (isinstance(access, str) and bool(access.strip())) or (
        isinstance(refresh, str) and bool(refresh.strip())
    )
    if not has_token:
        return None
    email: Optional[str] = None
    if claude_json_path is not None and claude_json_path.is_file():
        try:
            state = json.loads(claude_json_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            state = None
        if isinstance(state, dict):
            account = state.get("oauthAccount")
            if isinstance(account, dict):
                raw_email = account.get("emailAddress")
                if isinstance(raw_email, str) and raw_email.strip():
                    email = raw_email.strip()
    return {"email": email, "auth_method": "oauth"}


def _read_codex_token_meta(path: Path) -> Optional[dict]:
    """Read non-secret metadata from Codex's ``auth.json`` file."""
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    tokens = data.get("tokens")
    if isinstance(tokens, dict):
        access = tokens.get("access_token")
        refresh = tokens.get("refresh_token")
        has_token = (isinstance(access, str) and bool(access.strip())) or (
            isinstance(refresh, str) and bool(refresh.strip())
        )
        if has_token:
            method_raw = data.get("auth_mode")
            auth_method = (
                method_raw.strip()
                if isinstance(method_raw, str) and method_raw.strip()
                else "oauth"
            )
            return {
                "email": _decode_jwt_email(tokens.get("id_token")),
                "auth_method": auth_method,
            }
    api_key = data.get("OPENAI_API_KEY")
    if isinstance(api_key, str) and api_key.strip():
        return {"email": None, "auth_method": "api_key"}
    return None


def _read_provider_token_meta(
    provider: HarnessAuthProvider, root_dir: Path
) -> Optional[dict]:
    """Dispatch non-secret credential inspection for *provider* under *root_dir*."""
    token_path = root_dir / provider.token_rel_path
    if provider.name == "agy":
        return _read_agy_token_meta(token_path)
    if provider.name == "claude":
        return _read_claude_token_meta(token_path, root_dir / ".claude.json")
    if provider.name == "codex":
        return _read_codex_token_meta(token_path)
    return None


class PtyFlowHandle:
    """Process + PTY wrapper implementing read, write, poll, and cleanup."""

    def __init__(
        self,
        master_fd: int,
        proc: subprocess.Popen,
        *,
        on_cleanup: Optional[Callable[[], None]] = None,
    ):
        self._fd = master_fd
        self._proc = proc
        self._on_cleanup = on_cleanup
        self._lock = threading.Lock()
        self._closed = False

    def read_available(self, timeout: float = _POLL_INTERVAL_SECONDS) -> bytes:
        with self._lock:
            fd = self._fd
            closed = self._closed
        if closed or fd < 0:
            return b""
        try:
            readable, _, _ = select.select([fd], [], [], max(0.0, timeout))
        except (OSError, ValueError):
            return b""
        if not readable:
            return b""
        try:
            return os.read(fd, 8192)
        except OSError:
            return b""

    def write(self, data: bytes) -> None:
        with self._lock:
            if self._closed or self._fd < 0:
                raise HarnessAuthError(
                    409,
                    "flow_closed",
                    "The sign-in session is no longer accepting input.",
                )
            fd = self._fd
        try:
            view = memoryview(data)
            written = 0
            while written < len(view):
                n = os.write(fd, view[written:])
                if n <= 0:
                    raise OSError("short write to PTY")
                written += n
        except OSError as exc:
            raise HarnessAuthError(
                409,
                "flow_closed",
                "Could not deliver authorization code to sign-in process.",
            ) from exc

    def poll(self) -> Optional[int]:
        return self._proc.poll()

    def cleanup(self, quit_bytes: Optional[bytes] = None) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            fd = self._fd
            self._fd = -1
        if quit_bytes and fd >= 0:
            with contextlib.suppress(OSError):
                os.write(fd, quit_bytes)
                time.sleep(0.1)
        if fd >= 0:
            with contextlib.suppress(OSError):
                os.close(fd)
        if self._proc.poll() is None:
            with contextlib.suppress(OSError):
                self._proc.terminate()
            try:
                self._proc.wait(timeout=3)
            except subprocess.TimeoutExpired:
                with contextlib.suppress(OSError):
                    self._proc.kill()
                with contextlib.suppress(OSError, subprocess.TimeoutExpired):
                    self._proc.wait(timeout=2)
        if self._on_cleanup is not None:
            with contextlib.suppress(Exception):
                self._on_cleanup()


def _spawn_auth_container(
    provider: HarnessAuthProvider,
    flow_id: str,
    staging_dir: Path,
    mode: str,
) -> PtyFlowHandle:
    """Launch an ephemeral Podman container running *provider*'s login command on a PTY."""
    runtime = detect_runtime()
    repo_root = repo_root_path()
    base_image = os.environ.get("LMER_IMAGE") or resolve_image_tag(
        repo_root, variant=resolve_variant()
    )
    if not base_image or not image_exists(runtime, base_image):
        raise HarnessAuthError(
            503,
            "image_missing",
            f"Session image {base_image or 'lmer'} is not built locally. Run `lmer build` first.",
        )
    required_addons = resolve_addons(session_harness=provider.name)
    ok, resolved = ensure_addons(runtime, required_addons, repo_root)
    if not ok or not resolved:
        missing_label = ", ".join(required_addons)
        addon_flags = " ".join(f"--addon {name}" for name in required_addons)
        raise HarnessAuthError(
            503,
            "addon_missing",
            f"The {missing_label} addon image is unavailable. "
            f"Run `lmer build --addons-only {addon_flags}` first.",
        )

    _ensure_private_dir(staging_dir, stop_at=auth_root())
    container_name = f"lmer-auth-{provider.name}-{flow_id[:12]}"
    user = ambient_container_user()
    se = ",z" if _is_selinux_enforcing() else ""

    cmd = [
        runtime,
        "run",
        "--rm",
        "--init",
        "-it",
        "--name",
        container_name,
        f"--detach-keys={DETACH_KEYS}",
        "--label",
        f"{LABEL_MANAGED}=1",
        "--label",
        f"{LABEL_LAUNCHER}=platform-auth",
        "--security-opt",
        "no-new-privileges",
    ]
    if _is_selinux_enforcing():
        cmd += ["--security-opt", "label=disable"]
    if keep_id_applies(runtime, user):
        cmd += ["--userns=keep-id"]
    else:
        cmd += ["--userns=host"]

    addon_bins: list[str] = []
    for addon_name, addon_image in resolved:
        mount_dst = f"{ADDONS_MOUNT_ROOT}/{addon_name}"
        cmd += ["--mount", f"type=image,source={addon_image},destination={mount_dst},rw=false"]
        addon_bins.append(f"{mount_dst}/bin")
    path_env = ":".join([*addon_bins, "/usr/local/bin", "/usr/bin", "/bin"])

    cmd += [
        "--user",
        user,
        "--network=host",
        "-v",
        f"{staging_dir}:/home/developer:rw{se}",
        "-w",
        "/home/developer",
        "-e",
        "HOME=/home/developer",
        "-e",
        f"PATH={path_env}",
        "-e",
        "TERM=xterm-256color",
        "-e",
        "COLUMNS=240",
        "-e",
        "LINES=40",
        "-e",
        "BROWSER=/bin/true",
    ]
    if provider.name == "agy":
        cmd += [
            "-e",
            "AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1",
            "-e",
            "AGY_CLI_DISABLE_AUTO_UPDATE=true",
        ]
        if mode == "oob":
            cmd += ["-e", "ANTIGRAVITY_REMOTE_OOB_AUTH=1"]
        cmd += ["--entrypoint", f"{ADDONS_MOUNT_ROOT}/{provider.addon_name}/bin/agy", base_image]
    elif provider.name == "claude":
        cmd += [
            "-e",
            "DISABLE_AUTOUPDATER=1",
            "--entrypoint",
            f"{ADDONS_MOUNT_ROOT}/{provider.addon_name}/bin/claude",
            base_image,
            "auth",
            "login",
        ]
    elif provider.name == "codex":
        cmd += ["--entrypoint", f"{ADDONS_MOUNT_ROOT}/{provider.addon_name}/bin/codex", base_image, "login"]
        if mode == "oob":
            cmd.append("--device-auth")
    else:
        raise HarnessAuthError(
            500,
            "unsupported_harness",
            f"No container auth command configured for {provider.name!r}.",
        )

    master_fd, slave_fd = pty.openpty()
    try:
        fcntl.ioctl(
            slave_fd,
            termios.TIOCSWINSZ,
            struct.pack("HHHH", 40, 240, 0, 0),
        )
        proc = subprocess.Popen(
            cmd,
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
        )
    except BaseException:
        with contextlib.suppress(OSError):
            os.close(slave_fd)
        with contextlib.suppress(OSError):
            os.close(master_fd)
        raise
    os.close(slave_fd)

    def _force_remove_container() -> None:
        with contextlib.suppress(subprocess.SubprocessError, OSError):
            subprocess.run(
                [runtime, "rm", "-f", container_name],
                capture_output=True,
                timeout=15,
            )

    return PtyFlowHandle(master_fd, proc, on_cleanup=_force_remove_container)


@dataclass
class _AuthFlow:
    flow_id: str
    harness: str
    mode: str
    staging_dir: Path
    created_at: str
    expires_at: str
    deadline: float
    url_ready: threading.Event
    stop_event: threading.Event
    handle: object | None = None
    state: str = "starting"
    auth_url: Optional[str] = None
    user_code: Optional[str] = None
    needs_code: bool = True
    email: Optional[str] = None
    error: Optional[str] = None
    completed_at: Optional[str] = None
    thread: Optional[threading.Thread] = None

    def to_dict(self) -> dict:
        return {
            "flow_id": self.flow_id,
            "harness": self.harness,
            "state": self.state,
            "mode": self.mode,
            "auth_url": self.auth_url,
            "user_code": self.user_code,
            "needs_code": self.needs_code,
            "email": self.email,
            "error": self.error,
            "created_at": self.created_at,
            "expires_at": self.expires_at,
            "completed_at": self.completed_at,
        }


def _epoch_iso(epoch_seconds: float) -> str:
    return datetime.fromtimestamp(epoch_seconds, tz=timezone.utc).strftime(
        store.TS_FORMAT
    )


def _extract_cli_error(stripped_tail: str) -> Optional[str]:
    """Extract a scrubbed, user-friendly CLI error message from PTY output."""
    for regex in (_GOT_ERROR_RE, _ADDR_IN_USE_RE, _CLI_ERROR_RE):
        match = regex.search(stripped_tail)
        if match:
            raw = match.group(1) if match.lastindex else match.group(0)
            cleaned = _scrub_credentials(raw.strip())
            if cleaned:
                return store.clamp_text(cleaned, 300)
    return None


def _ensure_claude_onboarding(claude_json: Path, store_dir: Path) -> None:
    """Ensure platform-saved ``.claude.json`` marks onboarding complete without clobbering fields."""
    data: dict = {}
    if claude_json.is_file():
        try:
            parsed = json.loads(claude_json.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            data = parsed
        else:
            # Preserve corrupt/unusual bytes rather than discarding fields.
            return
    if data.get("hasCompletedOnboarding") is True:
        return
    data["hasCompletedOnboarding"] = True
    _atomic_write_bytes(
        claude_json,
        (json.dumps(data, indent=2) + "\n").encode("utf-8"),
        0o600,
        stop_at=store_dir,
    )


class HarnessAuthManager:
    """Thread-safe coordinator for harness interactive OAuth login flows."""

    def __init__(
        self,
        *,
        runner_factory: Optional[Callable[[HarnessAuthProvider, str, Path, str], object]] = None,
        host_home: Optional[Path] = None,
        ttl_seconds: float = FLOW_TTL_SECONDS,
        url_wait_timeout: float = URL_WAIT_TIMEOUT_SECONDS,
    ):
        self._runner_factory = runner_factory or _spawn_auth_container
        self._host_home = host_home
        self._ttl_seconds = ttl_seconds
        self._url_wait_timeout = url_wait_timeout
        self._lock = threading.Lock()
        self._flows: dict[str, _AuthFlow] = {}

    def _effective_host_home(self) -> Path:
        return self._host_home if self._host_home is not None else Path.home()

    def _require_provider(self, harness_name: str) -> HarnessAuthProvider:
        provider = PROVIDERS.get(harness_name)
        if provider is None:
            known = ", ".join(sorted(PROVIDERS))
            raise HarnessAuthError(
                404,
                "unknown_harness",
                f"Interactive platform login is not configured for {harness_name!r} (available: {known}).",
            )
        return provider

    def _active_flow_for(self, harness_name: str) -> Optional[_AuthFlow]:
        for flow in reversed(list(self._flows.values())):
            if flow.harness == harness_name and flow.state in _FLOW_STATES_ACTIVE:
                return flow
        return None

    def _prune_old_flows_locked(self) -> None:
        if len(self._flows) <= _MAX_RETAINED_FLOWS:
            return
        inactive_ids = [
            fid
            for fid, flow in self._flows.items()
            if flow.state not in _FLOW_STATES_ACTIVE
        ]
        while len(self._flows) > _MAX_RETAINED_FLOWS and inactive_ids:
            self._flows.pop(inactive_ids.pop(0), None)

    def _env_fallback_for_provider(
        self, provider: HarnessAuthProvider, host_home: Path
    ) -> Optional[tuple[str, str]]:
        if provider.name == "agy":
            if (os.environ.get("GEMINI_API_KEY") or "").strip() or (
                os.environ.get("GOOGLE_API_KEY") or ""
            ).strip():
                return ("env", "api_key")
            if get_bool_env("AGY_ADC_AUTH") and (
                host_home / ".config" / "gcloud" / "application_default_credentials.json"
            ).is_file():
                return ("adc", "adc")
            return None
        if provider.name == "claude":
            if (os.environ.get("CLAUDE_CODE_OAUTH_TOKEN") or "").strip():
                return ("env", "oauth")
            if (os.environ.get("ANTHROPIC_API_KEY") or "").strip():
                return ("env", "api_key")
            return None
        if provider.name == "codex":
            if (os.environ.get("CODEX_API_KEY") or "").strip() or (
                os.environ.get("OPENAI_API_KEY") or ""
            ).strip():
                return ("env", "api_key")
            return None
        return None

    def _status_for_provider(self, provider: HarnessAuthProvider) -> dict:
        store_dir = harness_store_dir(provider.name)
        platform_token = store_dir / provider.token_rel_path
        host_home = self._effective_host_home()

        connected = False
        source: Optional[str] = None
        email: Optional[str] = None
        auth_method: Optional[str] = None
        can_logout = platform_token.is_file()

        platform_meta = _read_provider_token_meta(provider, store_dir)
        if platform_meta is not None:
            connected = True
            source = "platform"
            email = platform_meta["email"]
            auth_method = platform_meta["auth_method"]
        else:
            host_meta = _read_provider_token_meta(provider, host_home)
            if host_meta is not None:
                connected = True
                source = "host"
                email = host_meta["email"]
                auth_method = host_meta["auth_method"]
            else:
                env_fallback = self._env_fallback_for_provider(provider, host_home)
                if env_fallback is not None:
                    connected = True
                    source, auth_method = env_fallback

        with self._lock:
            active = self._active_flow_for(provider.name)
            active_dict = active.to_dict() if active is not None else None

        return {
            "harness": provider.name,
            "label": provider.label,
            "provider_label": provider.provider_label,
            "login_label": provider.login_label,
            "connected": connected,
            "source": source,
            "email": email,
            "auth_method": auth_method,
            "can_logout": can_logout,
            "active_flow": active_dict,
        }

    def status(self, harness_name: str) -> dict:
        provider = self._require_provider(harness_name)
        return self._status_for_provider(provider)

    def list_statuses(self) -> list[dict]:
        return [
            self._status_for_provider(provider) for provider in PROVIDERS.values()
        ]

    def _stop_flow(
        self,
        flow: _AuthFlow,
        *,
        new_state: str,
        error: Optional[str] = None,
    ) -> dict:
        provider = PROVIDERS.get(flow.harness)
        quit_bytes = (
            provider.quit_bytes
            if provider is not None and new_state == "authenticated"
            else None
        )
        with self._lock:
            if flow.state in _FLOW_STATES_ACTIVE or new_state == "cancelled":
                if flow.state in _FLOW_STATES_ACTIVE:
                    flow.state = new_state
                    flow.error = error
                    flow.completed_at = store.utc_now_iso()
            snapshot = flow.to_dict()
            handle = flow.handle
        flow.stop_event.set()
        flow.url_ready.set()
        if handle is not None:
            handle.cleanup(quit_bytes=quit_bytes)
        thread = flow.thread
        if thread is not None and thread is not threading.current_thread():
            thread.join(timeout=2.0)
        shutil.rmtree(flow.staging_dir, ignore_errors=True)
        return snapshot

    def start_flow(
        self,
        harness_name: str,
        *,
        mode: str = "auto",
    ) -> dict:
        provider = self._require_provider(harness_name)
        norm_mode = (mode or "auto").strip().lower()
        if norm_mode not in VALID_MODES:
            valid = ", ".join(VALID_MODES)
            raise HarnessAuthError(
                400,
                "invalid_mode",
                f"Invalid auth mode {mode!r} (expected one of: {valid}).",
            )
        # ``auto`` is the remote-safe flow (pasted code / device code), never a
        # guess from the request's ``Host`` header: through ``ssh -L`` the
        # platform sees ``Host: localhost`` while the browser is on another
        # machine, and a loopback redirect there lands on nothing until the
        # flow expires. Loopback works only when the caller knows the browser
        # shares the platform host, so it is an explicit opt-in.
        effective_mode = "oob" if norm_mode == "auto" else norm_mode

        # Replace any prior active flow for this harness before launching a new one.
        with self._lock:
            existing = self._active_flow_for(provider.name)
        if existing is not None:
            self._stop_flow(existing, new_state="cancelled")

        flow_id = secrets.token_hex(16)
        staging_dir = staging_root() / store.path_component(flow_id)
        try:
            _ensure_private_dir(staging_dir, stop_at=auth_root())
            handle = self._runner_factory(provider, flow_id, staging_dir, effective_mode)
        except Exception:
            shutil.rmtree(staging_dir, ignore_errors=True)
            raise

        now_epoch = time.time()
        flow = _AuthFlow(
            flow_id=flow_id,
            harness=provider.name,
            mode=effective_mode,
            staging_dir=staging_dir,
            created_at=_epoch_iso(now_epoch),
            expires_at=_epoch_iso(now_epoch + self._ttl_seconds),
            deadline=time.monotonic() + self._ttl_seconds,
            url_ready=threading.Event(),
            stop_event=threading.Event(),
            handle=handle,
        )
        thread = threading.Thread(
            target=self._run_flow,
            args=(provider, flow),
            name=f"harness-auth-{provider.name}-{flow_id[:8]}",
            daemon=True,
        )
        flow.thread = thread
        with self._lock:
            self._flows[flow_id] = flow
            self._prune_old_flows_locked()
        thread.start()

        flow.url_ready.wait(timeout=self._url_wait_timeout)
        with self._lock:
            state = flow.state
            auth_url = flow.auth_url
            err = flow.error
            snapshot = flow.to_dict()

        if auth_url and state in ("awaiting_auth", "exchanging", "authenticated"):
            return snapshot
        if state in ("failed", "expired", "cancelled"):
            raise HarnessAuthError(
                503,
                "auth_start_failed",
                err or f"{provider.name} exited before starting sign-in.",
            )
        timeout_msg = f"Timed out waiting for {provider.name} to produce a {provider.provider_label} sign-in URL."
        self._stop_flow(
            flow,
            new_state="failed",
            error=timeout_msg,
        )
        raise HarnessAuthError(
            504,
            "auth_url_timeout",
            timeout_msg,
        )

    def _install_platform_credentials(
        self, provider: HarnessAuthProvider, staging_dir: Path
    ) -> dict:
        """Persist token + companion files from *staging_dir* atomically."""
        staged_token = staging_dir / provider.token_rel_path
        meta = _read_provider_token_meta(provider, staging_dir)
        if meta is None:
            raise HarnessAuthError(
                500,
                "token_unreadable",
                "Sign-in completed, but the generated credential file could not be read.",
            )
        store_dir = harness_store_dir(provider.name)
        _ensure_private_dir(store_dir, stop_at=auth_root())

        token_bytes = staged_token.read_bytes()
        dst_token = store_dir / provider.token_rel_path
        _atomic_write_bytes(dst_token, token_bytes, 0o600, stop_at=store_dir)

        for rel_path, file_mode in provider.extra_auth_files:
            src_extra = staging_dir / rel_path
            if src_extra.is_file():
                with contextlib.suppress(OSError):
                    _atomic_write_bytes(
                        store_dir / rel_path,
                        src_extra.read_bytes(),
                        file_mode,
                        stop_at=store_dir,
                    )

        if provider.name == "claude":
            _ensure_claude_onboarding(store_dir / ".claude.json", store_dir)

        installed_meta = _read_provider_token_meta(provider, store_dir)
        if installed_meta is None:
            raise HarnessAuthError(
                500,
                "token_unreadable",
                "Could not verify saved credential file.",
            )
        return installed_meta

    def _needs_code_for_flow(
        self, provider: HarnessAuthProvider, flow: _AuthFlow
    ) -> bool:
        if provider.name == "codex":
            return False
        if provider.name == "claude":
            return True
        return _needs_code_for_url(flow.auth_url or "")

    def _wait_before_install(
        self,
        provider: HarnessAuthProvider,
        flow: _AuthFlow,
        handle: object | None,
    ) -> None:
        if provider.name == "agy":
            flow.stop_event.wait(0.25)
            return
        # claude / codex exit cleanly right after flushing companion files (.claude.json).
        deadline = time.monotonic() + 1.0
        while time.monotonic() < deadline:
            if handle is not None and handle.poll() is not None:
                return
            if flow.stop_event.wait(0.05):
                return

    def _run_flow(self, provider: HarnessAuthProvider, flow: _AuthFlow) -> None:
        raw_buf = bytearray()
        sent_enter = False
        handle = flow.handle
        try:
            while not flow.stop_event.is_set():
                if time.monotonic() >= flow.deadline:
                    self._finish_locked(
                        flow,
                        "expired",
                        error="Sign-in timed out. Start a new login to try again.",
                    )
                    return

                chunk = handle.read_available(_POLL_INTERVAL_SECONDS) if handle is not None else b""
                if chunk:
                    raw_buf.extend(chunk)
                    raw_text = raw_buf.decode("utf-8", errors="replace")
                    stripped_text = _strip_ansi(raw_text)

                    if provider.name == "agy" and not sent_enter and (
                        "Google OAuth" in stripped_text
                        or "Select login method" in stripped_text
                    ):
                        if not flow.stop_event.wait(0.15):
                            with contextlib.suppress(HarnessAuthError):
                                if handle is not None:
                                    handle.write(b"\r")
                            sent_enter = True

                    if flow.auth_url is None:
                        auth_url = _extract_provider_auth_url(
                            provider, raw_text, stripped_text
                        )
                        if auth_url is not None:
                            with self._lock:
                                flow.auth_url = auth_url

                    if (
                        provider.name == "codex"
                        and flow.mode == "oob"
                        and flow.user_code is None
                    ):
                        user_code = _extract_device_user_code(provider, stripped_text)
                        if user_code is not None:
                            with self._lock:
                                flow.user_code = user_code

                    ready_to_present = flow.auth_url is not None and (
                        not (provider.name == "codex" and flow.mode == "oob")
                        or flow.user_code is not None
                    )
                    if ready_to_present and flow.state == "starting":
                        needs_code = self._needs_code_for_flow(provider, flow)
                        with self._lock:
                            if flow.state == "starting":
                                flow.needs_code = needs_code
                                flow.state = "awaiting_auth"
                        flow.url_ready.set()

                    if flow.auth_url is not None:
                        err_msg = _extract_cli_error(stripped_text)
                        if err_msg and _GOT_ERROR_RE.search(stripped_text):
                            self._finish_locked(flow, "failed", error=err_msg)
                            return

                # Check for saved OAuth token in staging directory.
                if _read_provider_token_meta(provider, flow.staging_dir) is not None:
                    self._wait_before_install(provider, flow, handle)
                    try:
                        meta = self._install_platform_credentials(provider, flow.staging_dir)
                    except (OSError, HarnessAuthError) as exc:
                        self._finish_locked(flow, "failed", error=str(exc))
                        return
                    self._finish_locked(
                        flow,
                        "authenticated",
                        email=meta["email"],
                    )
                    return

                exit_code = handle.poll() if handle is not None else 0
                if exit_code is not None:
                    if _read_provider_token_meta(provider, flow.staging_dir) is not None:
                        try:
                            meta = self._install_platform_credentials(provider, flow.staging_dir)
                        except (OSError, HarnessAuthError) as exc:
                            self._finish_locked(flow, "failed", error=str(exc))
                            return
                        self._finish_locked(
                            flow,
                            "authenticated",
                            email=meta["email"],
                        )
                        return
                    stripped_tail = _strip_ansi(raw_buf.decode("utf-8", errors="replace"))
                    message = _extract_cli_error(stripped_tail) or (
                        f"{provider.name} exited before sign-in finished (exit {exit_code})."
                    )
                    self._finish_locked(flow, "failed", error=message)
                    return
        except Exception:
            logger.exception("harness_auth_flow_crashed harness=%s", provider.name)
            self._finish_locked(
                flow,
                "failed",
                error=f"Unexpected error during {provider.name} sign-in.",
            )
        finally:
            flow.url_ready.set()
            if handle is not None:
                quit_bytes = provider.quit_bytes if flow.state == "authenticated" else None
                handle.cleanup(quit_bytes=quit_bytes)
            shutil.rmtree(flow.staging_dir, ignore_errors=True)

    def _finish_locked(
        self,
        flow: _AuthFlow,
        state: str,
        *,
        email: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        with self._lock:
            if flow.state not in _FLOW_STATES_ACTIVE:
                return
            flow.state = state
            if email is not None:
                flow.email = email
            flow.error = error
            flow.completed_at = store.utc_now_iso()
        flow.url_ready.set()

    def _get_flow(self, harness_name: str, flow_id: str) -> _AuthFlow:
        self._require_provider(harness_name)
        with self._lock:
            flow = self._flows.get(flow_id)
            if flow is None or flow.harness != harness_name:
                raise HarnessAuthError(
                    404,
                    "flow_not_found",
                    "Sign-in session not found or already cleared.",
                )
            return flow

    def get_flow(self, harness_name: str, flow_id: str) -> dict:
        flow = self._get_flow(harness_name, flow_id)
        with self._lock:
            return flow.to_dict()

    def submit_code(self, harness_name: str, flow_id: str, code: object) -> dict:
        flow = self._get_flow(harness_name, flow_id)
        provider = self._require_provider(harness_name)
        if not isinstance(code, str):
            raise HarnessAuthError(
                400,
                "invalid_code",
                f"Paste the authorization code shown by {provider.provider_label} after signing in.",
            )
        cleaned = code.strip()
        if (
            not cleaned
            or len(cleaned) > MAX_CODE_LEN
            or any(ord(ch) < 32 or ord(ch) == 127 for ch in cleaned)
        ):
            raise HarnessAuthError(
                400,
                "invalid_code",
                "Authorization code must be a single non-empty line without control characters.",
            )

        with self._lock:
            if flow.state not in ("awaiting_auth", "exchanging"):
                raise HarnessAuthError(
                    409,
                    "flow_not_awaiting_code",
                    f"Sign-in session is {flow.state} and cannot accept an authorization code.",
                )
            handle = flow.handle
            flow.state = "exchanging"
            flow.error = None

        if handle is None:
            raise HarnessAuthError(
                409,
                "flow_closed",
                "The sign-in process is no longer active.",
            )
        handle.write(cleaned.encode("utf-8") + b"\r")
        with self._lock:
            return flow.to_dict()

    def cancel_flow(self, harness_name: str, flow_id: str) -> dict:
        flow = self._get_flow(harness_name, flow_id)
        return self._stop_flow(flow, new_state="cancelled")

    def logout(self, harness_name: str) -> dict:
        provider = self._require_provider(harness_name)
        with self._lock:
            active = self._active_flow_for(provider.name)
        if active is not None:
            self._stop_flow(active, new_state="cancelled")

        store_dir = harness_store_dir(provider.name)
        for rel_path, _mode in (
            (provider.token_rel_path, 0o600),
            *provider.extra_auth_files,
        ):
            target = store_dir / rel_path
            with contextlib.suppress(OSError):
                target.unlink(missing_ok=True)
        return self.status(provider.name)

    def shutdown(self) -> None:
        with self._lock:
            flows = [
                flow
                for flow in self._flows.values()
                if flow.state in _FLOW_STATES_ACTIVE
            ]
        for flow in flows:
            self._stop_flow(flow, new_state="cancelled")
