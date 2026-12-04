"""Tests for platform harness click-auth flow and HTTP API routes."""

from __future__ import annotations

import base64
import json
import os
import pty
import queue
import stat
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from lmer_platform import api, config as cfg, harness_auth, projects, store
from lmer_platform import project_context as scope
from tests.conftest import strip_lmer_env
from tests.test_platform_projects import fleet  # noqa: F401
from tests.timing_budgets import stretch, wait_until

SECRET = "test-secret-value"
VALID_GOOGLE_AUTH_URL = (
    "https://accounts.google.com/o/oauth2/auth"
    "?access_type=offline&client_id=test-client"
    "&redirect_uri=https%3A%2F%2Fantigravity.google%2Foauth-callback"
    "&response_type=code&state=state123"
)
LOOPBACK_GOOGLE_AUTH_URL = (
    "https://accounts.google.com/o/oauth2/auth"
    "?access_type=offline&client_id=test-client"
    "&redirect_uri=http%3A%2F%2Flocalhost%3A43210%2Fauth%2Fcallback"
    "&response_type=code&state=state456"
)


def _bearer(token: str = SECRET) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture(autouse=True)
def _clean_env(monkeypatch):
    strip_lmer_env(monkeypatch)
    for var in (
        "GEMINI_API_KEY",
        "GOOGLE_API_KEY",
        "AGY_ADC_AUTH",
        "CLAUDE_CODE_OAUTH_TOKEN",
        "ANTHROPIC_API_KEY",
        "CODEX_API_KEY",
        "OPENAI_API_KEY",
        cfg.ENV_BIND_ADDRESS,
        cfg.ENV_BIND_PORT,
    ):
        monkeypatch.delenv(var, raising=False)


@pytest.fixture
def auth_dirs(tmp_path, monkeypatch):
    platform_root = tmp_path / "platform"
    host_home = tmp_path / "host"
    host_home.mkdir(parents=True)
    monkeypatch.setattr(store, "PLATFORM_DIR", str(platform_root))
    return platform_root, host_home


class _FakeFlowHandle:
    """Thread-safe simulated PTY handle driven by scripted queues."""

    def __init__(self, on_write=None):
        self.chunks: queue.Queue[bytes] = queue.Queue()
        self.written: list[bytes] = []
        self.quit_bytes: list[bytes | None] = []
        self.cleaned_up = False
        self.exit_code: int | None = None
        self._on_write = on_write

    def push(self, data: bytes) -> None:
        self.chunks.put(data)

    def read_available(self, timeout: float = 0.2) -> bytes:
        try:
            return self.chunks.get(timeout=min(timeout, 0.05))
        except queue.Empty:
            return b""

    def write(self, data: bytes) -> None:
        if self.cleaned_up:
            raise harness_auth.HarnessAuthError(409, "flow_closed", "closed")
        self.written.append(data)
        if self._on_write is not None:
            self._on_write(data, self)

    def poll(self) -> int | None:
        return self.exit_code

    def cleanup(self, quit_bytes: bytes | None = None) -> None:
        self.cleaned_up = True
        self.quit_bytes.append(quit_bytes)


def _wait_for_flow_state(
    manager: harness_auth.HarnessAuthManager,
    harness: str,
    flow_id: str,
    target_states: set[str],
    *,
    timeout: float = 5.0,
) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        snapshot = manager.get_flow(harness, flow_id)
        if snapshot["state"] in target_states:
            return snapshot
        time.sleep(0.02)
    raise AssertionError(
        f"flow {flow_id} did not reach {target_states}; last={manager.get_flow(harness, flow_id)}"
    )


def _menu_banner() -> bytes:
    return (
        b"\x1b[2JWelcome to the \x1b[38;5;69mAntigravity CLI\x1b[m.\n"
        b"Select login method:\n"
        b"> 1. Google OAuth\n"
    )


def _osc8_hyperlink(url: str) -> bytes:
    return f"\x1b]8;id=jk1;{url}\x07Click here to authenticate\x1b]8;;\x07\r\n".encode()


def _make_jwt(email: str) -> str:
    header = base64.urlsafe_b64encode(b'{"alg":"none"}').decode("ascii").rstrip("=")
    payload = base64.urlsafe_b64encode(json.dumps({"email": email}).encode("utf-8")).decode("ascii").rstrip("=")
    return f"{header}.{payload}.sig"


class TestStatusInspection:
    def test_status_reports_sources_and_never_leaks_secrets(self, auth_dirs, monkeypatch):
        _platform_root, host_home = auth_dirs
        mgr = harness_auth.HarnessAuthManager(host_home=host_home)

        empty = mgr.status("agy")
        assert empty["connected"] is False
        assert empty["source"] is None
        assert empty["email"] is None
        assert empty["can_logout"] is False
        assert empty["login_label"] == "Login with Google"

        # Host GCP ADC requires BOTH AGY_ADC_AUTH and the credentials file.
        adc = host_home / ".config" / "gcloud" / "application_default_credentials.json"
        adc.parent.mkdir(parents=True)
        adc.write_text('{"client_secret":"super-secret-adc"}')
        assert mgr.status("agy")["connected"] is False
        monkeypatch.setenv("AGY_ADC_AUTH", "true")
        adc_status = mgr.status("agy")
        assert adc_status["connected"] is True
        assert adc_status["source"] == "adc"
        assert "super-secret-adc" not in json.dumps(adc_status)

        # Env key beats ADC.
        monkeypatch.setenv("GEMINI_API_KEY", "AIza-secret-gemini-key")
        env_status = mgr.status("agy")
        assert env_status["source"] == "env"
        assert env_status["auth_method"] == "api_key"
        assert "AIza-secret-gemini-key" not in json.dumps(env_status)

        # Host OAuth file beats env API key.
        host_tok = host_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        host_tok.parent.mkdir(parents=True)
        host_tok.write_text(
            json.dumps(
                {
                    "token": "host-oauth-secret-value",
                    "id_token_email": "host@example.com",
                    "auth_method": "oauth",
                }
            )
        )
        host_status = mgr.status("agy")
        assert host_status["source"] == "host"
        assert host_status["email"] == "host@example.com"
        assert host_status["can_logout"] is False
        assert "host-oauth-secret-value" not in json.dumps(host_status)

        # Platform-managed OAuth file beats host OAuth file.
        plat_tok = harness_auth.harness_store_dir("agy") / ".gemini/antigravity-cli/antigravity-oauth-token"
        plat_tok.parent.mkdir(parents=True)
        plat_tok.write_text(
            json.dumps(
                {
                    "token": "platform-oauth-secret-value",
                    "id_token_email": "plat@example.com",
                    "auth_method": "oauth",
                }
            )
        )
        plat_status = mgr.status("agy")
        assert plat_status["source"] == "platform"
        assert plat_status["email"] == "plat@example.com"
        assert plat_status["can_logout"] is True
        assert "platform-oauth-secret-value" not in json.dumps(plat_status)

    def test_corrupt_or_tokenless_file_is_not_connected(self, auth_dirs):
        _platform_root, host_home = auth_dirs
        mgr = harness_auth.HarnessAuthManager(host_home=host_home)
        plat_tok = harness_auth.harness_store_dir("agy") / ".gemini/antigravity-cli/antigravity-oauth-token"
        plat_tok.parent.mkdir(parents=True)
        plat_tok.write_text("{not valid json")
        assert mgr.status("agy")["connected"] is False

        plat_tok.write_text(json.dumps({"id_token_email": "nobody@example.com"}))
        assert mgr.status("agy")["connected"] is False

    def test_claude_and_codex_statuses_and_env_fallbacks(self, auth_dirs, monkeypatch):
        _platform_root, host_home = auth_dirs
        mgr = harness_auth.HarnessAuthManager(host_home=host_home)

        listed = mgr.list_statuses()
        assert [row["harness"] for row in listed] == ["agy", "claude", "codex"]
        assert [row["login_label"] for row in listed] == [
            "Login with Google",
            "Login with Anthropic",
            "Login with OpenAI",
        ]

        # Claude env fallbacks: ANTHROPIC_API_KEY then CLAUDE_CODE_OAUTH_TOKEN.
        monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-secret-123")
        s_key = mgr.status("claude")
        assert s_key["connected"] is True
        assert s_key["source"] == "env"
        assert s_key["auth_method"] == "api_key"
        assert "sk-ant-secret-123" not in json.dumps(s_key)

        monkeypatch.setenv("CLAUDE_CODE_OAUTH_TOKEN", "sk-ant-oat-secret-456")
        s_tok = mgr.status("claude")
        assert s_tok["source"] == "env"
        assert s_tok["auth_method"] == "oauth"
        assert "sk-ant-oat-secret-456" not in json.dumps(s_tok)

        # Host Claude credential file beats env vars.
        host_creds = host_home / ".claude" / ".credentials.json"
        host_creds.parent.mkdir(parents=True)
        host_creds.write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "claude-host-access", "refreshToken": "claude-host-refresh"}})
        )
        (host_home / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": "claude-host@example.com"}})
        )
        s_host = mgr.status("claude")
        assert s_host["source"] == "host"
        assert s_host["email"] == "claude-host@example.com"
        assert s_host["can_logout"] is False
        assert "claude-host-access" not in json.dumps(s_host)

        # Platform Claude file beats host file.
        plat_claude = harness_auth.harness_store_dir("claude")
        (plat_claude / ".claude").mkdir(parents=True)
        (plat_claude / ".claude" / ".credentials.json").write_text(
            json.dumps({"claudeAiOauth": {"accessToken": "claude-plat-access"}})
        )
        (plat_claude / ".claude.json").write_text(
            json.dumps({"oauthAccount": {"emailAddress": "claude-plat@example.com"}})
        )
        s_plat = mgr.status("claude")
        assert s_plat["source"] == "platform"
        assert s_plat["email"] == "claude-plat@example.com"
        assert s_plat["can_logout"] is True
        assert "claude-plat-access" not in json.dumps(s_plat)

        # Codex env fallback and host/platform JWT email extraction.
        monkeypatch.setenv("CODEX_API_KEY", "sk-codex-secret")
        codex_env = mgr.status("codex")
        assert codex_env["source"] == "env"
        assert codex_env["auth_method"] == "api_key"
        assert "sk-codex-secret" not in json.dumps(codex_env)

        host_codex = host_home / ".codex" / "auth.json"
        host_codex.parent.mkdir(parents=True)
        jwt = _make_jwt("codex-host@example.com")
        host_codex.write_text(
            json.dumps(
                {
                    "auth_mode": "chatgpt",
                    "tokens": {
                        "id_token": jwt,
                        "access_token": "codex-host-access",
                        "refresh_token": "codex-host-refresh",
                    },
                }
            )
        )
        codex_host = mgr.status("codex")
        assert codex_host["source"] == "host"
        assert codex_host["email"] == "codex-host@example.com"
        assert codex_host["auth_method"] == "chatgpt"
        assert "codex-host-access" not in json.dumps(codex_host)
        assert jwt not in json.dumps(codex_host)


class TestFlowEngine:
    def test_plain_google_url_split_across_chunks_is_not_truncated(self):
        provider = harness_auth.PROVIDERS["agy"]
        cut = VALID_GOOGLE_AUTH_URL.index("redirect_uri=") + len("redirect_uri=h")
        partial = "Open this URL to sign in:\r\n" + VALID_GOOGLE_AUTH_URL[:cut]
        assert harness_auth._extract_provider_auth_url(provider, partial, partial) is None
        complete = "Open this URL to sign in:\r\n" + VALID_GOOGLE_AUTH_URL + "\r\n"
        assert (
            harness_auth._extract_provider_auth_url(provider, complete, complete)
            == VALID_GOOGLE_AUTH_URL
        )
        # A URL ended by an escape sequence alone is complete too, though the
        # stripped text has nothing after it.
        raw = "\x1b[4m" + VALID_GOOGLE_AUTH_URL + "\x1b[0m"
        stripped = harness_auth._strip_ansi(raw)
        assert stripped.endswith(VALID_GOOGLE_AUTH_URL)
        assert harness_auth._extract_provider_auth_url(provider, raw, stripped) == VALID_GOOGLE_AUTH_URL

    def test_url_allowlist_and_mode_auto_resolution(self, auth_dirs):
        _platform_root, host_home = auth_dirs
        modes_seen: list[str] = []

        def factory(_provider, _flow_id, _staging, mode):
            modes_seen.append(mode)
            handle = _FakeFlowHandle()
            handle.push(_menu_banner())
            handle.push(b"\x1b]8;id=bad;https://evil.example.com/oauth\x07bad\x1b]8;;\x07\n")
            url = LOOPBACK_GOOGLE_AUTH_URL if mode == "loopback" else VALID_GOOGLE_AUTH_URL
            chunk = _osc8_hyperlink(url)
            split = len(chunk) // 2
            handle.push(chunk[:split])
            handle.push(chunk[split:])
            return handle

        mgr = harness_auth.HarnessAuthManager(runner_factory=factory, host_home=host_home)
        try:
            # ``auto`` is always the remote-safe pasted-code flow: an SSH
            # tunnel sends ``Host: localhost`` while the browser is elsewhere,
            # so the platform cannot tell where the browser is.
            auto_flow = mgr.start_flow("agy", mode="auto")
            assert auto_flow["mode"] == "oob"
            assert auto_flow["needs_code"] is True
            assert auto_flow["auth_url"] == VALID_GOOGLE_AUTH_URL

            # Loopback only when the caller explicitly asks for it.
            loop_flow = mgr.start_flow("agy", mode="loopback")
            assert loop_flow["mode"] == "loopback"
            assert loop_flow["needs_code"] is False
            assert loop_flow["auth_url"] == LOOPBACK_GOOGLE_AUTH_URL
            assert modes_seen == ["oob", "loopback"]

            with pytest.raises(harness_auth.HarnessAuthError) as exc_info:
                mgr.start_flow("agy", mode="bogus")
            assert exc_info.value.status == 400
        finally:
            mgr.shutdown()

    def test_complete_oob_flow_installs_token_and_cleans_staging(self, auth_dirs):
        _platform_root, host_home = auth_dirs
        captured: dict = {}

        def factory(provider, _flow_id, staging_dir, _mode):
            def on_write(data: bytes, h: _FakeFlowHandle) -> None:
                if data == b"\r":
                    h.push(_osc8_hyperlink(VALID_GOOGLE_AUTH_URL))
                elif data == b"4/0valid-auth-code\r":
                    tok_path = staging_dir / provider.token_rel_path
                    tok_path.parent.mkdir(parents=True, exist_ok=True)
                    tok_path.write_text(
                        json.dumps(
                            {
                                "auth_method": "oauth",
                                "id_token_email": "alice@example.com",
                                "token": "oauth-secret-payload-999",
                            }
                        )
                    )
                    state_path = staging_dir / ".gemini/antigravity-cli/jetski_state.pbtxt"
                    state_path.write_text("onboarding_complete: true\n")

            handle = _FakeFlowHandle(on_write=on_write)
            handle.push(_menu_banner())
            captured["handle"] = handle
            captured["staging_dir"] = staging_dir
            return handle

        mgr = harness_auth.HarnessAuthManager(runner_factory=factory, host_home=host_home)
        try:
            started = mgr.start_flow("agy", mode="oob")
            assert started["state"] == "awaiting_auth"
            assert started["auth_url"] == VALID_GOOGLE_AUTH_URL
            assert b"\r" in captured["handle"].written

            for bad in ("", "   ", "code\nnewline", "bad\x1bseq"):
                with pytest.raises(harness_auth.HarnessAuthError) as exc_info:
                    mgr.submit_code("agy", started["flow_id"], bad)
                assert exc_info.value.status == 400

            submitted = mgr.submit_code("agy", started["flow_id"], "  4/0valid-auth-code  ")
            assert submitted["state"] == "exchanging"

            done = _wait_for_flow_state(mgr, "agy", started["flow_id"], {"authenticated"})
            assert done["email"] == "alice@example.com"
            assert done["completed_at"] is not None

            installed_tok = harness_auth.harness_store_dir("agy") / ".gemini/antigravity-cli/antigravity-oauth-token"
            assert installed_tok.is_file()
            assert stat.S_IMODE(installed_tok.stat().st_mode) == 0o600
            installed_state = harness_auth.harness_store_dir("agy") / ".gemini/antigravity-cli/jetski_state.pbtxt"
            assert installed_state.read_text() == "onboarding_complete: true\n"
            assert stat.S_IMODE(installed_state.stat().st_mode) == 0o600

            # Staging directory deleted and /quit sent on cleanup.
            time.sleep(0.05)
            assert not captured["staging_dir"].exists()
            assert b"/quit\r" in captured["handle"].quit_bytes
        finally:
            mgr.shutdown()

    def test_error_output_marks_failed_and_preserves_existing_token(self, auth_dirs):
        _platform_root, host_home = auth_dirs
        existing = harness_auth.harness_store_dir("agy") / ".gemini/antigravity-cli/antigravity-oauth-token"
        existing.parent.mkdir(parents=True)
        existing.write_text(json.dumps({"token": "keep-existing", "id_token_email": "kept@example.com"}))
        staging_seen: list[Path] = []

        def factory(_provider, _flow_id, staging_dir, _mode):
            staging_seen.append(staging_dir)

            def on_write(data: bytes, h: _FakeFlowHandle) -> None:
                if data == b"\r":
                    h.push(_osc8_hyperlink(VALID_GOOGLE_AUTH_URL))
                elif data.endswith(b"\r"):
                    h.push(b"\x1b[31mGot an error:\x1b[m token exchange failed: invalid_grant\r\n")

            handle = _FakeFlowHandle(on_write=on_write)
            handle.push(_menu_banner())
            return handle

        mgr = harness_auth.HarnessAuthManager(runner_factory=factory, host_home=host_home)
        try:
            started = mgr.start_flow("agy", mode="oob")
            mgr.submit_code("agy", started["flow_id"], "wrong-code")
            failed = _wait_for_flow_state(mgr, "agy", started["flow_id"], {"failed"})
            assert "token exchange failed: invalid_grant" in failed["error"]
            assert "wrong-code" not in failed["error"]
            assert json.loads(existing.read_text())["token"] == "keep-existing"
            time.sleep(0.05)
            assert not staging_seen[0].exists()
        finally:
            mgr.shutdown()

    def test_expiry_cancel_and_logout_cleanup(self, auth_dirs):
        _platform_root, host_home = auth_dirs
        host_tok = host_home / ".gemini" / "antigravity-cli" / "antigravity-oauth-token"
        host_tok.parent.mkdir(parents=True)
        host_tok.write_text(json.dumps({"token": "host-tok"}))

        handles: list[tuple[_FakeFlowHandle, Path]] = []

        def factory(_provider, _flow_id, staging_dir, _mode):
            handle = _FakeFlowHandle()
            handle.push(_osc8_hyperlink(VALID_GOOGLE_AUTH_URL))
            handles.append((handle, staging_dir))
            return handle

        mgr = harness_auth.HarnessAuthManager(
            runner_factory=factory, host_home=host_home, ttl_seconds=0.25
        )
        try:
            flow1 = mgr.start_flow("agy", mode="oob")
            cancelled = mgr.cancel_flow("agy", flow1["flow_id"])
            assert cancelled["state"] == "cancelled"
            assert handles[0][0].cleaned_up
            assert not handles[0][1].exists()

            flow2 = mgr.start_flow("agy", mode="oob")
            expired = _wait_for_flow_state(mgr, "agy", flow2["flow_id"], {"expired"}, timeout=2.0)
            assert "timed out" in expired["error"].lower()
            # Expiry publishes the state before the flow thread cleans up (#768).
            wait_until(lambda: handles[1][0].cleaned_up and not handles[1][1].exists(),
                       budget=stretch(10.0))
            assert handles[1][0].cleaned_up
            assert not handles[1][1].exists()

            plat_tok = harness_auth.harness_store_dir("agy") / ".gemini/antigravity-cli/antigravity-oauth-token"
            plat_tok.parent.mkdir(parents=True)
            plat_tok.write_text(json.dumps({"token": "plat-tok"}))
            after_logout = mgr.logout("agy")
            assert not plat_tok.exists()
            assert host_tok.exists()
            assert after_logout["source"] == "host"
            assert after_logout["can_logout"] is False
        finally:
            mgr.shutdown()

    def test_real_pty_flow_handle_roundtrip(self, tmp_path):
        master_fd, slave_fd = pty.openpty()
        proc = subprocess.Popen(
            [
                sys.executable,
                "-c",
                "import sys; sys.stdout.write('READY\\n'); sys.stdout.flush(); "
                "line = sys.stdin.readline().strip(); print('GOT:' + line, flush=True)",
            ],
            stdin=slave_fd,
            stdout=slave_fd,
            stderr=slave_fd,
            close_fds=True,
        )
        os.close(slave_fd)
        handle = harness_auth.PtyFlowHandle(master_fd, proc)
        try:
            deadline = time.monotonic() + 3.0
            buf = b""
            while b"READY" not in buf and time.monotonic() < deadline:
                buf += handle.read_available(0.2)
            assert b"READY" in buf
            handle.write(b"hello-pty\r")
            while b"GOT:hello-pty" not in buf and time.monotonic() < deadline:
                buf += handle.read_available(0.2)
            assert b"GOT:hello-pty" in buf
        finally:
            handle.cleanup()

    def test_claude_login_flow_code_install_and_logout(self, auth_dirs):
        _platform_root, host_home = auth_dirs
        captured: dict = {}

        def factory(provider, _flow_id, staging_dir, _mode):
            def on_write(data: bytes, _h: _FakeFlowHandle) -> None:
                if data == b"authcode#state123\r":
                    tok_path = staging_dir / provider.token_rel_path
                    tok_path.parent.mkdir(parents=True, exist_ok=True)
                    tok_path.write_text(
                        json.dumps({"claudeAiOauth": {"accessToken": "claude-secret-access", "refreshToken": "claude-secret-refresh"}})
                    )
                    (staging_dir / ".claude.json").write_text(
                        json.dumps({"oauthAccount": {"emailAddress": "claude@example.com"}})
                    )

            handle = _FakeFlowHandle(on_write=on_write)
            url_msg = (
                b"Opening browser to sign in\r\nIf the browser didn't open, visit:\r\n"
                b"https://claude.ai/oauth/authorize?z-token12345\r\n"
                b"Paste code here if prompted > "
            )
            split = len(url_msg) // 2
            handle.push(url_msg[:split])
            handle.push(url_msg[split:])
            captured["handle"] = handle
            return handle

        mgr = harness_auth.HarnessAuthManager(runner_factory=factory, host_home=host_home)
        try:
            started = mgr.start_flow("claude", mode="loopback")
            assert started["auth_url"] == "https://claude.ai/oauth/authorize?z-token12345"
            assert started["needs_code"] is True
            assert started["user_code"] is None

            mgr.submit_code("claude", started["flow_id"], "authcode#state123")
            done = _wait_for_flow_state(mgr, "claude", started["flow_id"], {"authenticated"})
            assert done["email"] == "claude@example.com"
            assert "claude-secret" not in json.dumps(done)

            store_dir = harness_auth.harness_store_dir("claude")
            cred_file = store_dir / ".claude" / ".credentials.json"
            state_file = store_dir / ".claude.json"
            assert cred_file.is_file()
            assert stat.S_IMODE(cred_file.stat().st_mode) == 0o600
            assert stat.S_IMODE(state_file.stat().st_mode) == 0o600
            saved_state = json.loads(state_file.read_text())
            assert saved_state["oauthAccount"]["emailAddress"] == "claude@example.com"
            assert saved_state["hasCompletedOnboarding"] is True
            assert captured["handle"].quit_bytes == [None]

            logged_out = mgr.logout("claude")
            assert logged_out["connected"] is False
            assert not cred_file.exists()
            assert not state_file.exists()
        finally:
            mgr.shutdown()

    def test_codex_loopback_and_device_auth_flows(self, auth_dirs):
        _platform_root, host_home = auth_dirs

        def factory(provider, _flow_id, staging_dir, mode):
            handle = _FakeFlowHandle()
            if mode == "loopback":
                url_msg = (
                    b"Starting local login server on http://localhost:1455.\r\n"
                    b"https://auth.openai.com/oauth/authorize?response_type=code&state=abc123\r\n\r\n"
                )
                split = len(url_msg) // 2
                handle.push(url_msg[:split])
                handle.push(url_msg[split:])
            else:
                handle.push(b"1. Open this link in your browser\r\n   https://auth.openai.com/codex/device\r\n\r\n")
                handle.push(b"2. Enter this one-time code (expires in 15 minutes)\r\n   4T1F-17XWG\r\n")

            def _write_codex_auth():
                time.sleep(0.08)
                tok = staging_dir / provider.token_rel_path
                tok.parent.mkdir(parents=True, exist_ok=True)
                tok.write_text(
                    json.dumps(
                        {
                            "auth_mode": "chatgpt",
                            "tokens": {
                                "id_token": _make_jwt(f"codex-{mode}@example.com"),
                                "access_token": "codex-secret-access",
                                "refresh_token": "codex-secret-refresh",
                            },
                        }
                    )
                )

            import threading
            threading.Thread(target=_write_codex_auth, daemon=True).start()
            return handle

        mgr = harness_auth.HarnessAuthManager(runner_factory=factory, host_home=host_home)
        try:
            loop = mgr.start_flow("codex", mode="loopback")
            assert loop["auth_url"] == "https://auth.openai.com/oauth/authorize?response_type=code&state=abc123"
            assert loop["needs_code"] is False
            assert loop["user_code"] is None
            done_loop = _wait_for_flow_state(mgr, "codex", loop["flow_id"], {"authenticated"})
            assert done_loop["email"] == "codex-loopback@example.com"
            assert "codex-secret" not in json.dumps(done_loop)

            mgr.logout("codex")
            dev = mgr.start_flow("codex", mode="oob")
            assert dev["auth_url"] == "https://auth.openai.com/codex/device"
            assert dev["user_code"] == "4T1F-17XWG"
            assert dev["needs_code"] is False
            done_dev = _wait_for_flow_state(mgr, "codex", dev["flow_id"], {"authenticated"})
            assert done_dev["email"] == "codex-oob@example.com"
        finally:
            mgr.shutdown()

    def test_spawn_auth_container_builds_argv_and_addons(self, auth_dirs, monkeypatch):
        _platform_root, _host_home = auth_dirs
        monkeypatch.setattr(harness_auth, "detect_runtime", lambda: "podman")
        monkeypatch.setattr(harness_auth, "repo_root_path", lambda: Path("/tmp/repo"))
        monkeypatch.setattr(harness_auth, "resolve_variant", lambda: "base")
        monkeypatch.setattr(harness_auth, "resolve_image_tag", lambda *_a, **_k: "lmer:dev")
        monkeypatch.setattr(harness_auth, "image_exists", lambda *_a, **_k: True)
        monkeypatch.setattr(harness_auth, "ambient_container_user", lambda: "1000:1000")
        monkeypatch.setattr(harness_auth, "keep_id_applies", lambda *_a, **_k: True)
        monkeypatch.setattr(harness_auth, "_is_selinux_enforcing", lambda: False)
        monkeypatch.setattr(harness_auth.pty, "openpty", lambda: (101, 102))
        monkeypatch.setattr(harness_auth.fcntl, "ioctl", lambda *_a, **_k: 0)
        monkeypatch.setattr(harness_auth.os, "close", lambda _fd: None)

        ensure_calls: list[tuple[str, ...]] = []

        def fake_ensure(_rt, addons, _root):
            ensure_calls.append(tuple(addons))
            return True, [(a, f"lmer-addon-{a}:latest") for a in addons]

        monkeypatch.setattr(harness_auth, "ensure_addons", fake_ensure)

        popen_cmds: list[list[str]] = []

        def fake_popen(cmd, **_kwargs):
            popen_cmds.append(cmd)
            return SimpleNamespace(poll=lambda: None)

        monkeypatch.setattr(harness_auth.subprocess, "Popen", fake_popen)

        for harness_name, mode in (("codex", "oob"), ("codex", "loopback"), ("claude", "loopback"), ("agy", "oob")):
            staging = harness_auth.staging_root() / f"{harness_name}-{mode}"
            harness_auth._spawn_auth_container(
                harness_auth.PROVIDERS[harness_name], "flow1234567890", staging, mode
            )

        assert ensure_calls == [("node", "codex"), ("node", "codex"), ("claude",), ("agy",)]

        codex_oob = popen_cmds[0]
        assert "type=image,source=lmer-addon-node:latest,destination=/opt/addons/node,rw=false" in codex_oob
        assert "type=image,source=lmer-addon-codex:latest,destination=/opt/addons/codex,rw=false" in codex_oob
        assert "PATH=/opt/addons/node/bin:/opt/addons/codex/bin:/usr/local/bin:/usr/bin:/bin" in codex_oob
        assert any(arg.endswith(":/home/developer:rw") for arg in codex_oob)
        assert codex_oob[-3:] == ["lmer:dev", "login", "--device-auth"]

        codex_loop = popen_cmds[1]
        assert "--device-auth" not in codex_loop
        assert codex_loop[-2:] == ["lmer:dev", "login"]

        claude_cmd = popen_cmds[2]
        assert "DISABLE_AUTOUPDATER=1" in claude_cmd
        assert claude_cmd[-3:] == ["lmer:dev", "auth", "login"]

        agy_cmd = popen_cmds[3]
        assert "AGY_CLI_FORCE_FILE_TOKEN_STORAGE=1" in agy_cmd
        assert "ANTIGRAVITY_REMOTE_OOB_AUTH=1" in agy_cmd


class TestHttpRoutes:
    def test_routes_require_auth_and_drive_full_lifecycle(self, auth_dirs):
        platform_root, host_home = auth_dirs
        cfg.load()

        def factory(provider, _flow_id, staging_dir, _mode):
            def on_write(data: bytes, _h: _FakeFlowHandle) -> None:
                if data == b"4/0http-code\r":
                    tok = staging_dir / provider.token_rel_path
                    tok.parent.mkdir(parents=True, exist_ok=True)
                    tok.write_text(
                        json.dumps(
                            {
                                "auth_method": "oauth",
                                "id_token_email": "http@example.com",
                                "token": "http-top-secret-token",
                            }
                        )
                    )

            handle = _FakeFlowHandle(on_write=on_write)
            handle.push(_osc8_hyperlink(VALID_GOOGLE_AUTH_URL))
            return handle

        mgr = harness_auth.HarnessAuthManager(runner_factory=factory, host_home=host_home)
        app = api.create_app(
            cfg.load(),
            SECRET,
            state_builder=lambda *_a, **_k: {"runs": [], "sessions": [], "attention": []},
            harness_auth_manager=mgr,
        )
        with TestClient(app) as client:
            for method, path in (
                ("GET", "/api/harness-auth"),
                ("POST", "/api/harness-auth/agy/start"),
                ("GET", "/api/harness-auth/agy/flows/missing"),
                ("POST", "/api/harness-auth/agy/flows/missing/code"),
                ("DELETE", "/api/harness-auth/agy/flows/missing"),
                ("POST", "/api/harness-auth/agy/logout"),
            ):
                resp = client.request(method, path, json={"code": "x"} if method == "POST" else None)
                assert resp.status_code == 401, (method, path)

            listed = client.get("/api/harness-auth", headers=_bearer())
            assert listed.status_code == 200
            assert listed.json()["harnesses"][0]["harness"] == "agy"
            assert listed.json()["harnesses"][0]["connected"] is False

            assert client.post("/api/harness-auth/unknown/start", headers=_bearer()).status_code == 404
            assert client.get("/api/harness-auth/agy/flows/nope", headers=_bearer()).status_code == 404

            started = client.post(
                "/api/harness-auth/agy/start",
                headers={**_bearer(), "Host": "platform.example.com"},
                json={},
            )
            assert started.status_code == 200
            flow = started.json()
            assert flow["auth_url"] == VALID_GOOGLE_AUTH_URL
            assert flow["mode"] == "oob"
            assert flow["needs_code"] is True

            bad_code = client.post(
                f"/api/harness-auth/agy/flows/{flow['flow_id']}/code",
                headers=_bearer(),
                json={"code": ""},
            )
            assert bad_code.status_code == 400

            submitted = client.post(
                f"/api/harness-auth/agy/flows/{flow['flow_id']}/code",
                headers=_bearer(),
                json={"code": "4/0http-code"},
            )
            assert submitted.status_code == 200

            deadline = time.monotonic() + 5.0
            polled = {}
            while time.monotonic() < deadline:
                r = client.get(
                    f"/api/harness-auth/agy/flows/{flow['flow_id']}",
                    headers=_bearer(),
                )
                assert r.status_code == 200
                polled = r.json()
                if polled["state"] == "authenticated":
                    break
                time.sleep(0.02)
            assert polled["state"] == "authenticated"
            assert polled["email"] == "http@example.com"
            assert "http-top-secret-token" not in json.dumps(polled)

            conflict = client.post(
                f"/api/harness-auth/agy/flows/{flow['flow_id']}/code",
                headers=_bearer(),
                json={"code": "another-code"},
            )
            assert conflict.status_code == 409

            after = client.get("/api/harness-auth", headers=_bearer()).json()
            assert after["harnesses"][0]["connected"] is True
            assert after["harnesses"][0]["email"] == "http@example.com"
            assert "http-top-secret-token" not in json.dumps(after)

            # Start a second flow and cancel it via DELETE.
            flow2 = client.post("/api/harness-auth/agy/start", headers=_bearer()).json()
            cancelled = client.delete(
                f"/api/harness-auth/agy/flows/{flow2['flow_id']}",
                headers=_bearer(),
            )
            assert cancelled.status_code == 200
            assert cancelled.json()["state"] == "cancelled"

            logged_out = client.post("/api/harness-auth/agy/logout", headers=_bearer())
            assert logged_out.status_code == 200
            assert logged_out.json()["connected"] is False

    def test_non_projects_mode_forbids_assistant_and_connector(self, auth_dirs):
        """The operator-only refusal holds outside projects mode too.

        ``project_api.resolve_binding`` returns before any check when projects
        are off, so the handler's own check is what keeps a prompt-injectable
        assistant (or a connector) from installing a login every session on
        the host would then run under.
        """
        _platform_root, host_home = auth_dirs
        factory_calls: list[str] = []

        def factory(provider, _flow_id, _staging_dir, _mode):
            factory_calls.append(provider.name)
            handle = _FakeFlowHandle()
            handle.push(_osc8_hyperlink(VALID_GOOGLE_AUTH_URL))
            return handle

        mgr = harness_auth.HarnessAuthManager(runner_factory=factory, host_home=host_home)
        app = api.create_app(
            cfg.load(),
            SECRET,
            state_builder=lambda *_a, **_k: {"runs": [], "sessions": [], "attention": []},
            harness_auth_manager=mgr,
        )
        with TestClient(app) as client:
            assert projects.enabled() is False
            operator_flow = client.post(
                "/api/harness-auth/agy/start", headers=_bearer(), json={}
            )
            assert operator_flow.status_code == 200, operator_flow.text
            flow_id = operator_flow.json()["flow_id"]
            assert factory_calls == ["agy"]

            assistant = cfg.mint_assistant_credential()
            connector = cfg.mint_connector_credential("slack-bridge", "slack")
            for credential in (assistant, connector):
                headers = _bearer(credential)
                for method, path, body in (
                    ("GET", "/api/harness-auth", None),
                    ("POST", "/api/harness-auth/codex/start", {}),
                    ("GET", f"/api/harness-auth/agy/flows/{flow_id}", None),
                    ("POST", f"/api/harness-auth/agy/flows/{flow_id}/code", {"code": "x"}),
                    ("DELETE", f"/api/harness-auth/agy/flows/{flow_id}", None),
                    ("POST", "/api/harness-auth/agy/logout", None),
                ):
                    resp = client.request(method, path, headers=headers, json=body)
                    assert resp.status_code == 403, (credential is assistant, method, path, resp.text)
                    assert resp.json()["detail"]["code"] == "operator_only"

            # Nothing the refused callers sent reached the flow engine.
            assert factory_calls == ["agy"]
            still = client.get(f"/api/harness-auth/agy/flows/{flow_id}", headers=_bearer())
            assert still.status_code == 200
            assert still.json()["state"] == "awaiting_auth"
        mgr.shutdown()

    def test_projects_mode_allows_operator_without_workspace_and_forbids_assistant(
        self, fleet, tmp_path
    ):
        projects.migrate()
        assert projects.enabled() is True

        def factory(_provider, _flow_id, _staging_dir, _mode):
            handle = _FakeFlowHandle()
            handle.push(_osc8_hyperlink(VALID_GOOGLE_AUTH_URL))
            return handle

        mgr = harness_auth.HarnessAuthManager(
            runner_factory=factory, host_home=tmp_path / "host"
        )
        secret = cfg.ensure_secret(fleet)
        app = api.create_app(
            fleet,
            secret,
            state_builder=lambda *_a, **_k: {"runs": [], "sessions": [], "attention": []},
            harness_auth_manager=mgr,
        )
        with TestClient(app, headers=_bearer(secret)) as client:
            alpha = client.post("/api/projects", json={"name": "Alpha"}).json()
            assert client.get("/api/harness-auth").status_code == 200
            started = client.post("/api/harness-auth/agy/start", json={})
            assert started.status_code == 200, started.text
            flow_id = started.json()["flow_id"]
            assert client.get(f"/api/harness-auth/agy/flows/{flow_id}").status_code == 200

            with scope.bound(alpha["id"]):
                assistant_token = cfg.active_assistant_credential()
            asst_headers = _bearer(assistant_token)
            assert client.get("/api/harness-auth", headers=asst_headers).status_code == 403
            assert (
                client.post(
                    "/api/harness-auth/agy/start", headers=asst_headers, json={}
                ).status_code
                == 403
            )
            assert (
                client.post(
                    f"/api/harness-auth/agy/flows/{flow_id}/code",
                    headers=asst_headers,
                    json={"code": "x"},
                ).status_code
                == 403
            )
            assert (
                client.delete(
                    f"/api/harness-auth/agy/flows/{flow_id}", headers=asst_headers
                ).status_code
                == 403
            )
            assert (
                client.post(
                    "/api/harness-auth/agy/logout", headers=asst_headers
                ).status_code
                == 403
            )
