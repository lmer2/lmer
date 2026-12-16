"""``lmer-ctl`` — the assistant's client for the platform API (T102, spec §8.2).

The CLI was specified, dropped as "just a wrapper over the REST API", and asked
for again to take the composing of those requests off the assistant. That history
is what these tests are shaped by: a wrapper's only failure mode is *disagreeing
with the thing it wraps*, so almost everything here is a claim about equivalence
rather than behaviour.

What is pinned, and why each one is a way this could rot:

- **Every verb is one documented route.** The table in
  :data:`ROUTE_TABLE` is the command surface, and it is re-derived against the
  app's own routes — a typo'd path would otherwise be a 404 the assistant reports
  to the operator as a broken fleet, which is the exact failure the ``orchestrate``
  taskdef warns about.
- **The two answer verbs stay two.** ``answer`` writes into a live session's
  channel and ``runs answer`` starts a container. The API index calls this the one
  mistake that starts a container nobody asked for; a CLI that merged them would
  make it a typo away.
- **No logic of its own.** An omitted flag is absent from the body rather than
  ``null`` (several routes distinguish those), a refusal is passed through with the
  daemon's status rather than interpreted, and the run-key split is the only
  parsing there is.
- **The credential is a header and nothing else.** No flag accepts it, it is never
  formatted into a URL or a query string, and a reply that echoed it is scrubbed.
  This process runs inside the session whose terminal is written to disk and
  served to a browser.
- **Configuration is the pair the host already writes.** Same two variables the
  ``orchestrate`` taskdef names; absent, the refusal names them and never prints
  the value of either.

The end-to-end tests drive the real FastAPI app through
:func:`lmer_platform.ctl.main`'s transport seam, so the daemon's own statuses —
the 429 at the cap, the 410 for a channel whose session is gone, the 404 for a
session that never existed — are the ones the CLI is seen to pass through.
"""

import argparse
import io
import json
import os
import re
from dataclasses import dataclass

import pytest
from fastapi.testclient import TestClient

from ask_channel import protocol
from lmer_platform import api, ask, assistant, ctl, registry, store
from lmer_platform import config as cfg
from tests.conftest import strip_lmer_env

SECRET = "test-secret-value"

#: The base URL a ``TestClient`` answers on. Set in the environment like the real
#: one, so every end-to-end test goes through :func:`ctl.resolve_endpoint`.
BASE_URL = "http://testserver"

RUN_KEY = "gitlab.example.com/agents/global/develop-141"
RUN_FIELDS = {
    "host": "gitlab.example.com",
    "project": "agents/global",
    "slug": "develop-141",
}
OTHER_KEY = "gitlab.example.com/agents/global/review-mr-163"
OTHER_FIELDS = {
    "host": "gitlab.example.com",
    "project": "agents/global",
    "slug": "review-mr-163",
}


@pytest.fixture(autouse=True)
def _clean_lmer_env(monkeypatch):
    strip_lmer_env(monkeypatch)


@pytest.fixture
def platform_root(tmp_path, monkeypatch):
    root = tmp_path / "platform"
    monkeypatch.setattr(store, "PLATFORM_DIR", str(root))
    return root


@pytest.fixture
def config(platform_root):
    return cfg.load()


@pytest.fixture
def fake_state():
    """A canned fleet view, so a routing test needs no work repo."""

    def builder(config, *, force_pull=False):
        return {
            "schema": 1,
            "generated_at": "2026-07-29T12:00:00Z",
            "runs": [],
            "attention": [],
            "totals": {"runs": 0, "live": 0, "attention": 0},
        }

    return builder


@pytest.fixture
def client(config, fake_state):
    return Local(TestClient(api.create_app(config, SECRET, state_builder=fake_state)))


@pytest.fixture
def configured(monkeypatch):
    """The environment the host writes into the assistant's container."""
    monkeypatch.setenv(ctl.ENV_PLATFORM_URL, BASE_URL)
    monkeypatch.setenv(ctl.ENV_PLATFORM_CREDENTIAL, SECRET)


@dataclass
class Reply:
    """The two attributes :func:`ctl._emit` reads off a response."""

    status_code: int = 200
    text: str = "{}"


class Local:
    """The real app as a transport for :func:`ctl.main`.

    Wrapped rather than handed over directly for one reason: ``TestClient`` warns
    about a *timeout* argument, since an in-process ASGI call has no socket to
    time one out on. That the flag is forwarded at all is :class:`Recorder`'s
    claim to make.
    """

    def __init__(self, client):
        self.client = client
        self.app = client.app

    def request(self, method, url, *, timeout=None, **kwargs):
        return self.client.request(method, url, **kwargs)


class Recorder:
    """A transport that records the request and answers a canned reply.

    For the claims about *what was sent* — a real reply cannot show that the
    credential was in a header rather than the query string.
    """

    def __init__(self, reply=None):
        self.reply = reply or Reply()
        self.calls = []

    def request(self, method, url, *, params=None, json=None, headers=None,
                timeout=None):
        self.calls.append({
            "method": method, "url": url, "params": params, "json": json,
            "headers": headers, "timeout": timeout,
        })
        return self.reply


def run(argv, transport, capsys):
    """``(exit_code, stdout, stderr)`` for one invocation."""
    code = ctl.main(list(argv), transport=transport)
    captured = capsys.readouterr()
    return code, captured.out, captured.err


def ok(argv, transport, capsys):
    """Run *argv*, require success, return the JSON it printed on stdout."""
    code, out, err = run(argv, transport, capsys)
    assert code == 0, err
    assert err == "", "a successful call printed to stderr"
    return json.loads(out)


def refused(argv, transport, capsys):
    """Run *argv*, require a nonzero exit, return the JSON it printed on stderr."""
    code, out, err = run(argv, transport, capsys)
    assert code == ctl.EXIT_FAILURE
    assert out == "", "a failure printed to stdout, where a caller reads results"
    return json.loads(err)


def build(*argv):
    """The :class:`ctl.Call` an argv produces, with no HTTP anywhere near it."""
    args = ctl.create_parser().parse_args(list(argv))
    return args.call(args)


def registered_session(session_id="s-20260729-aaaa", *, pid=None):
    """A session in the registry, with no control plane behind it.

    Registered here rather than borrowed from ``tests/test_platform_ask.py``: the
    channel tests need a *reader* on the other side of the mount and wire up a fake
    control plane for it, and nothing in this file does — what is being tested is
    which route a verb calls, so the daemon's answer only has to be the daemon's.
    A dead ``pid`` is how the 410 side is reached.
    """
    registry.register(
        session_id,
        kind="worker",
        pid=os.getpid() if pid is None else pid,
        run={"host": "gitlab.example.com", "project": "agents/global",
             "slug": "develop-141"},
        task={"taskdef": "develop", "target": "issue-141"},
        log_path=str(store.logs_dir() / f"{session_id}.log"),
        started_at="2026-07-29T09:00:00Z",
    )
    log = store.logs_dir() / f"{session_id}.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_bytes(b"")
    return session_id


# --- configuration: the pair the host writes ---------------------------------

def test_the_variables_are_the_ones_the_host_actually_writes():
    """Spelled in ``ctl`` rather than imported, to keep the module's imports off
    the spawn stack — so the copy is pinned here instead."""
    assert ctl.ENV_PLATFORM_URL == assistant.ENV_PLATFORM_URL
    assert ctl.ENV_PLATFORM_CREDENTIAL == assistant.ENV_PLATFORM_CREDENTIAL
    assert ctl.ENV_PLATFORM_UNREACHABLE == assistant.ENV_PLATFORM_UNREACHABLE


@pytest.mark.parametrize("present", [(), (ctl.ENV_PLATFORM_URL,),
                                     (ctl.ENV_PLATFORM_CREDENTIAL,)])
def test_a_half_configured_session_is_refused_by_name(
    monkeypatch, capsys, present
):
    """All-or-nothing, because that is how the host writes them: a URL with no
    credential is a 401 machine. The refusal has to name both, since the agent
    reading it has to tell the operator which variable to set."""
    for name in present:
        monkeypatch.setenv(name, "set-to-something")

    payload = refused(["status"], Recorder(), capsys)

    assert payload["error"] == "configuration"
    assert ctl.ENV_PLATFORM_URL in payload["detail"]
    assert ctl.ENV_PLATFORM_CREDENTIAL in payload["detail"]


def test_the_refusal_relays_the_reason_the_host_recorded(monkeypatch, capsys):
    """``LMER_PLATFORM_UNREACHABLE`` is the one sentence the assistant can give
    the operator instead of "it does not work"."""
    monkeypatch.setenv(
        ctl.ENV_PLATFORM_UNREACHABLE,
        "bound to 127.0.0.1 and the runtime is docker",
    )
    payload = refused(["status"], Recorder(), capsys)
    assert "bound to 127.0.0.1 and the runtime is docker" in payload["detail"]


def test_the_refusal_never_echoes_the_credential(monkeypatch, capsys):
    """The half-configured case is the tempting place to print what *was* found."""
    monkeypatch.setenv(ctl.ENV_PLATFORM_CREDENTIAL, SECRET)
    code, out, err = run(["status"], Recorder(), capsys)
    assert code == ctl.EXIT_FAILURE
    assert SECRET not in err + out


def test_a_trailing_slash_on_the_url_does_not_double_up(monkeypatch, capsys):
    monkeypatch.setenv(ctl.ENV_PLATFORM_URL, BASE_URL + "/")
    monkeypatch.setenv(ctl.ENV_PLATFORM_CREDENTIAL, SECRET)
    recorder = Recorder()
    ok(["status"], recorder, capsys)
    assert recorder.calls[0]["url"] == f"{BASE_URL}/api/state"


def test_the_timeout_reaches_the_transport(configured, capsys):
    """Sized for a spawn, which answers only once the container is up — so the
    default has to be the one that travels, not one a client library supplies."""
    default = Recorder()
    ok(["status"], default, capsys)
    assert default.calls[0]["timeout"] == ctl.DEFAULT_TIMEOUT_SECONDS

    override = Recorder()
    ok(["--timeout", "5", "status"], override, capsys)
    assert override.calls[0]["timeout"] == 5.0


def test_a_transport_failure_is_reported_as_unreachable(configured, capsys):
    """Distinct from a configuration failure: this one is news about the fleet."""
    import requests

    class Dead:
        def request(self, *args, **kwargs):
            raise requests.ConnectionError("connection refused")

    payload = refused(["status"], Dead(), capsys)
    assert payload["error"] == "unreachable"
    assert BASE_URL in payload["detail"]


# --- the credential ----------------------------------------------------------

def option_strings(parser):
    """Every flag this CLI accepts, walking into the subcommand groups."""
    for action in parser._actions:
        yield from action.option_strings
        if isinstance(action, argparse._SubParsersAction):
            for child in action.choices.values():
                yield from option_strings(child)


def test_no_flag_anywhere_accepts_the_credential():
    """argv is world-readable and a harness echoes a command into the transcript
    this session writes to disk, so there must be no way to pass it as an
    argument — not even one nobody uses."""
    flags = list(option_strings(ctl.create_parser()))
    assert flags, "the walk found nothing, so it is not checking anything"
    for flag in flags:
        assert not re.search(r"secret|token|credential|password", flag), flag


def test_the_credential_is_rejected_as_an_argument(configured, capsys):
    with pytest.raises(SystemExit) as exc:
        ctl.main(["--secret", SECRET, "status"], transport=Recorder())
    assert exc.value.code == 2


def test_the_credential_travels_only_in_the_header(configured, capsys):
    """A URL is echoed into ``requests``' own exception messages, and a query
    string into any proxy log between here and the daemon."""
    recorder = Recorder()
    ok(["runs", "meta", "get", RUN_KEY], recorder, capsys)
    call = recorder.calls[0]

    assert call["headers"]["Authorization"] == f"Bearer {SECRET}"
    assert SECRET not in call["url"]
    assert SECRET not in json.dumps(call["params"])
    assert SECRET not in json.dumps(call["json"])


def test_a_reply_that_echoed_the_credential_is_scrubbed(configured, capsys):
    """No route does today. One that did would otherwise disclose it here."""
    recorder = Recorder(Reply(500, json.dumps({"detail": f"boom {SECRET}"})))
    payload = refused(["status"], recorder, capsys)
    assert SECRET not in json.dumps(payload)
    assert "<redacted>" in payload["body"]["detail"]


def test_a_reply_that_is_not_json_still_leaves_json_on_the_stream(
    configured, capsys
):
    """Something between here and the daemon can answer HTML — a proxy, a tunnel.
    The consumer parses whatever it is handed, so the wrapper is the contract."""
    recorder = Recorder(Reply(502, "<html>bad gateway</html>"))
    payload = refused(["status"], recorder, capsys)
    assert payload["status"] == 502
    assert "bad gateway" in payload["body"]["detail"]


def test_a_wrong_credential_comes_back_as_the_daemons_401(
    monkeypatch, client, capsys
):
    """Which is also what proves the header is what authenticates the request."""
    monkeypatch.setenv(ctl.ENV_PLATFORM_URL, BASE_URL)
    monkeypatch.setenv(ctl.ENV_PLATFORM_CREDENTIAL, "not-the-secret")
    payload = refused(["status"], client, capsys)
    assert payload == {"error": "http", "status": 401,
                       "body": {"detail": payload["body"]["detail"]}}


# --- the command surface: one verb, one route --------------------------------

#: ``(argv, method, path, params, body)`` for every verb this CLI has. The whole
#: command surface is here on purpose: this is the table the taskdef teaches and
#: the one a reviewer reads to check that nothing composite crept in.
ROUTE_TABLE = [
    (["status"], "GET", "/api/state", None, None),
    (["health"], "GET", "/api/health", None, None),
    (["spawn-options"], "GET", "/api/spawn-options", {}, None),
    (["spawn-options", "--target", "issue-141", "--repo-url", "git@x:y.git"],
     "GET", "/api/spawn-options",
     {"target": "issue-141", "repo_url": "git@x:y.git"}, None),
    (["spawn", "develop", "issue-141", "--title", "auth rate-limit fix"],
     "POST", "/api/sessions", None,
     {"taskdef": "develop", "target": "issue-141",
      "title": "auth rate-limit fix"}),
    (["spawn", "review", "mr-163", "--preset", "sol", "--agents", "2",
      "--model", "opus", "--effort", "High", "--harness", "codex", "--ports", "2",
      "--repo-url", "git@x:y.git", "--description", "the follow-up review"],
     "POST", "/api/sessions", None,
     {"taskdef": "review", "target": "mr-163", "preset": "sol", "agents": "2",
      "model": "opus", "effort": "high", "harness": "codex", "ports": 2,
      "repo_url": "git@x:y.git", "description": "the follow-up review"}),
    # A slot spawn names no preset: the slot supplies it (#245).
    (["spawn", "develop", "issue-245", "--slot", "webapp"],
     "POST", "/api/sessions", None,
     {"taskdef": "develop", "target": "issue-245", "slot": "webapp"}),
    # #407: a message rides the session's bus, stamped with this caller's
    # channel; the keystroke form (--no-newline) stays a raw PTY write.
    (["send", "s-1", "the review is posted, fix the two majors"], "POST",
     "/api/sessions/s-1/comms", None,
     {"kind": "message", "text": "the review is posted, fix the two majors"}),
    (["send", "s-1", "!206 was merged"], "POST",
     "/api/sessions/s-1/comms", None,
     {"kind": "message", "text": "!206 was merged"}),
    (["send", "s-1", "half a thought", "--no-newline"], "POST",
     "/api/sessions/s-1/input", None,
     {"data": "half a thought", "append_newline": False}),
    (["command", "s-1", "/followup rebase please"], "POST",
     "/api/sessions/s-1/comms", None,
     {"kind": "command", "text": "/followup rebase please"}),
    (["comms", "s-1", "--since", "40", "--timeout", "10"], "GET",
     "/api/sessions/s-1/comms", {"since": 40, "timeout": 10.0}, None),
    (["feed", "--since", "7"], "GET", "/api/comms/feed", {"since": 7}, None),
    (["log", "s-1"], "GET", "/api/sessions/s-1/log", {}, None),
    (["log", "s-1", "--offset", "-4096", "--limit", "4096",
      "--source", "host"],
     "GET", "/api/sessions/s-1/log",
     {"offset": -4096, "limit": 4096, "source": "host"}, None),
    (["messages", "s-1", "--since", "-20"], "GET",
     "/api/sessions/s-1/messages", {"since": -20}, None),
    (["questions", "s-1"], "GET", "/api/sessions/s-1/ask", None, None),
    (["answer", "s-1", "q-7", "prep-release"], "POST",
     "/api/sessions/s-1/ask/q-7/answer", None, {"answer": "prep-release"}),
    (["answer", "s-1", "q-7", "--option", "2"], "POST",
     "/api/sessions/s-1/ask/q-7/answer", None, {"option": 2}),
    (["answer", "s-1", "20261022-194257-7-12523/000003", "prep-release"], "POST",
     "/api/sessions/s-1/comms", None,
     {"kind": "answer", "in_reply_to": "20261022-194257-7-12523/000003", "text": "prep-release"}),
    (["answer", "s-1", "20261022-194257-7-12523/000003", "--option", "2"], "POST",
     "/api/sessions/s-1/comms", None,
     {"kind": "answer", "in_reply_to": "20261022-194257-7-12523/000003", "option": 2}),
    (["wind-down", "s-1"], "POST", "/api/sessions/s-1/wind-down", None, {}),
    (["wind-down", "s-1", "--note", "skip the MR"], "POST",
     "/api/sessions/s-1/wind-down", None, {"note": "skip the MR"}),
    (["exit", "s-1"], "POST", "/api/sessions/s-1/exit", None, {}),
    (["me"], "GET", "/api/assistant", None, None),
    (["orders", "get"], "GET", "/api/assistant/instructions", None, None),
    (["orders", "set", "spawn reviewers with sol"], "POST",
     "/api/assistant/instructions", None,
     {"instructions": "spawn reviewers with sol"}),
    (["orders", "list"], "GET", "/api/assistant/instructions/temporary", None, None),
    (["orders", "add", "dev runs use astra", "--title", "Weekly limit", "--until", "2099-01-01", "--all-projects"],
     "POST", "/api/assistant/instructions/temporary", None,
     {"title": "Weekly limit", "text": "dev runs use astra", "expires_at": "2099-01-01", "scope": "all"}),
    (["orders", "edit", "ab12cd34", "--version", "2", "--no-until", "--this-project"],
     "PATCH", "/api/assistant/instructions/temporary/ab12cd34", None,
     {"version": 2, "expires_at": None, "scope": "project"}),
    (["orders", "edit", "ab12cd34", "--version", "3", "new wording"],
     "PATCH", "/api/assistant/instructions/temporary/ab12cd34", None, {"version": 3, "text": "new wording"}),
    (["orders", "rm", "ab12cd34", "--version", "4"],
     "DELETE", "/api/assistant/instructions/temporary/ab12cd34", {"version": 4}, None),
    (["handoff", "get"], "GET", "/api/assistant/handoff", None, None),
    (["handoff", "set", "two runs in flight"], "POST",
     "/api/assistant/handoff", None, {"handoff": "two runs in flight"}),
    (["pending", "take"], "POST", "/api/assistant/pending", None, {}),
    (["task", "list"], "GET", "/api/assistant/tasks", None, None),
    (["task", "add", "Merge !12", "--kind", "merge", "--state", "reviewed · green", "--description", "Closes #34."],
     "POST", "/api/assistant/tasks", None,
     {"title": "Merge !12", "kind": "merge", "state": "reviewed · green", "description": "Closes #34."}),
    (["task", "update", "t-0a1b2c3d", "--state", "pipeline green"],
     "PATCH", "/api/assistant/tasks/t-0a1b2c3d", None, {"state": "pipeline green"}),
    (["task", "done", "t-0a1b2c3d"], "DELETE", "/api/assistant/tasks/t-0a1b2c3d", None, None),
    (["runs", "candidates"], "GET", "/api/runs/candidates", None, None),
    (["runs", "adopt", RUN_KEY], "POST", "/api/runs/adopt", None, RUN_FIELDS),
    (["runs", "adopt", RUN_KEY, "--note", "the operator's own run"], "POST",
     "/api/runs/adopt", None, {**RUN_FIELDS, "note": "the operator's own run"}),
    (["runs", "forget", RUN_KEY], "POST", "/api/runs/forget", None, RUN_FIELDS),
    (["runs", "answer", RUN_KEY, "yes, rebase"], "POST", "/api/runs/answer",
     None, {**RUN_FIELDS, "answer": "yes, rebase"}),
    (["runs", "resume", RUN_KEY, "--taskdef", "review", "--direction", "go on"],
     "POST", "/api/runs/resume", None,
     {**RUN_FIELDS, "taskdef": "review", "direction": "go on"}),
    # --session has to arrive as the body's session_id: dropped, the resume
    # continues whichever launch the run resolves to — the newest — so an
    # operator naming an older one would be answered about a different record.
    (["runs", "resume", RUN_KEY, "--session", "20260824-165230-2-31245"],
     "POST", "/api/runs/resume", None,
     {**RUN_FIELDS, "session_id": "20260824-165230-2-31245"}),
    # The named spelling travels verbatim too, so the address a fleet row shows
    # can be pasted straight back (lmer_platform.resume._require_session matches
    # on both halves).
    (["runs", "resume", RUN_KEY, "--session",
      "20260824-165230-2-31245--auth-rate-limit"],
     "POST", "/api/runs/resume", None,
     {**RUN_FIELDS, "session_id": "20260824-165230-2-31245--auth-rate-limit"}),
    (["runs", "meta", "get", RUN_KEY], "GET", "/api/runs/meta",
     RUN_FIELDS, None),
    (["runs", "meta", "set", RUN_KEY, "--title", "auth fix"], "POST",
     "/api/runs/meta", None, {**RUN_FIELDS, "title": "auth fix"}),
    (["runs", "relations", RUN_KEY], "GET", "/api/runs/relations",
     RUN_FIELDS, None),
    (["runs", "relate", RUN_KEY, OTHER_KEY], "POST", "/api/runs/relate", None,
     {**RUN_FIELDS, "related": OTHER_FIELDS}),
    (["runs", "unrelate", RUN_KEY, OTHER_KEY], "POST", "/api/runs/unrelate",
     None, {**RUN_FIELDS, "related": OTHER_FIELDS}),
    (["runs", "mute", RUN_KEY], "POST", "/api/runs/mute", None, RUN_FIELDS),
    (["runs", "unmute", RUN_KEY], "POST", "/api/runs/unmute", None, RUN_FIELDS),
    (["runs", "mute", "--session", "s-chat"], "POST", "/api/sessions/s-chat/mute",
     None, None),
    (["runs", "unmute", "--session", "s-chat"], "POST",
     "/api/sessions/s-chat/unmute", None, None),
    # #631: a card with no run identity is forgotten by its session.
    (["runs", "forget", "--session", "s-chat"], "POST",
     "/api/sessions/s-chat/forget", None, None),
    # #604: no verb takes a person — the daemon resolves who asked.
    (["time", "status"], "GET", "/api/time/status", {}, None),
    (["time", "status", "--record", "s-a/000004", "--project", "w-1"], "GET",
     "/api/time/status", {"project": "w-1", "record": "s-a/000004"}, None),
    (["time", "start", "--project", "w-1"], "POST", "/api/time/start", None,
     {"project": "w-1"}),
    (["time", "start", "--project", "w-1", "--client", "acme", "--title", "checkout",
      "--field", "task_id=abc123", "--field", "note=a=b", "--record", "s-a/000004"],
     "POST", "/api/time/start", None,
     {"project": "w-1", "client": "acme", "title": "checkout", "record": "s-a/000004",
      "fields": {"task_id": "abc123", "note": "a=b"}}),
    (["time", "stop"], "POST", "/api/time/stop", None, {}),
    (["time", "stop", "--record", "s-a/000004"], "POST", "/api/time/stop", None,
     {"record": "s-a/000004"}),
    (["task", "add", "Merge !12", "--run", "forge.test/team/app/fix-12"], "POST", "/api/assistant/tasks",
     None, {"title": "Merge !12", "run": "forge.test/team/app/fix-12"}),
    (["task", "update", "t-1", "--run", ""], "PATCH", "/api/assistant/tasks/t-1", None, {"run": ""}),
    # #753: the working-away hold.
    (["time", "away", "--note", "reviewing PRs", "--for", "1h"], "POST", "/api/time/away", None,
     {"note": "reviewing PRs", "minutes": 60}),
    (["time", "away", "--note", "call", "--for", "15m", "--project", "w-1", "--field", "task_id=abc",
      "--record", "s-a/000004"], "POST", "/api/time/away", None,
     {"note": "call", "minutes": 15, "project": "w-1", "record": "s-a/000004",
      "fields": {"task_id": "abc"}}),
    (["time", "back"], "DELETE", "/api/time/away", None, {}),
    (["time", "back", "--record", "s-a/000004"], "DELETE", "/api/time/away", None,
     {"record": "s-a/000004"}),
    (["time", "set", "--title", "#604 now"], "PATCH", "/api/time/current", None,
     {"title": "#604 now"}),
    (["time", "set", "--client", "", "--field", "task_id=abc123", "--record", "s-a/000004"],
     "PATCH", "/api/time/current", None,
     {"client": "", "record": "s-a/000004", "fields": {"task_id": "abc123"}}),
    (["time", "auto", "off"], "PUT", "/api/time/auto", None, {"on": False}),
    (["time", "auto", "on", "--record", "s-a/000004"], "PUT", "/api/time/auto", None,
     {"on": True, "record": "s-a/000004"}),
    (["time", "entries"], "GET", "/api/time/entries", {}, None),
    (["time", "entries", "--from", "2026-10-01", "--to", "2026-10-31", "--project", "webshop",
      "--client", "acme", "--handler", "tracker-x", "--status", "held"],
     "GET", "/api/time/entries",
     {"from": "2026-10-01", "to": "2026-10-31", "project": "webshop", "client": "acme",
      "handler": "tracker-x", "status": "held"}, None),
    # #668: the settings a chat-driven setup reaches.
    (["time", "settings"], "GET", "/api/time/settings", None, None),
    (["time", "person", "add", "sam", "--name", "Sam", "--slack", "U0SAM", "--matrix", "@sam:example.org"],
     "POST", "/api/time/people", None,
     {"key": "sam", "name": "Sam", "slack": ["U0SAM"], "matrix": ["@sam:example.org"]}),
    (["time", "person", "set", "sam", "--add", "slack:U0NEW", "--clear-matrix"], "PATCH",
     "/api/time/people/sam", None, {"matrix": [], "add": ["slack:U0NEW"]}),
    (["time", "person", "remove", "sam"], "DELETE", "/api/time/people/sam", None, None),
    # #777: the operator's track-time flag.
    (["time", "person", "add", "sam", "--track"], "POST", "/api/time/people", None,
     {"key": "sam", "track_time": True}),
    (["time", "person", "set", "sam", "--no-track"], "PATCH", "/api/time/people/sam", None,
     {"track_time": False}),
    (["time", "defaults", "set", "--tracking", "off", "--idle-grace-minutes", "20",
      "--default-person", ""], "PATCH", "/api/time/defaults", None,
     {"tracking": False, "idle_grace_minutes": "20", "default_person": ""}),
    (["time", "defaults", "set", "--count-actions", "off"], "PATCH", "/api/time/defaults", None,
     {"count_actions": False}),
    (["time", "me", "--key", "sam", "--name", "Sam"], "POST", "/api/time/me", None,
     {"key": "sam", "name": "Sam"}),
    (["time", "me"], "POST", "/api/time/me", None, {}),
    (["time", "project", "set", "--handler", "board", "--client", "acme", "--client", "globex"],
     "PATCH", "/api/time/project", None, {"handler": "board", "clients": ["acme", "globex"]}),
    (["time", "project", "set", "--project", "w-1", "--clear-clients", "--idle-grace-minutes", "",
      "--key", "webshop"], "PATCH", "/api/time/project", None,
     {"project": "w-1", "clients": "", "idle_grace_minutes": "", "project_key": "webshop"}),
]


@pytest.mark.parametrize("argv, method, path, params, body", ROUTE_TABLE)
def test_a_verb_is_one_route_and_the_arguments_it_was_given(
    argv, method, path, params, body
):
    call = build(*argv)
    assert (call.method, call.path) == (method, path)
    assert call.params == params
    assert call.body == body


@pytest.mark.parametrize("argv", [
    ["time", "away", "--note", "x", "--for", "45m"],
    ["time", "away", "--for", "1h"],
])
def test_a_hold_needs_a_note_and_one_of_the_lengths(configured, capsys, argv):
    transport = Recorder()
    with pytest.raises(SystemExit):
        ctl.main(argv, transport=transport)
    assert transport.calls == []


def test_time_set_with_nothing_to_change_is_refused_before_the_request(configured, capsys):
    transport = Recorder()
    assert ctl.main(["time", "set", "--record", "s-a/000004"], transport=transport) == ctl.EXIT_FAILURE
    assert transport.calls == []
    assert "--title, --client or --field" in capsys.readouterr().err


@pytest.mark.parametrize("argv, words", [
    (["time", "person", "set", "sam"], "--name, --slack, --matrix, --add"),
    (["time", "defaults", "set"], "at least one setting"),
    (["time", "project", "set", "--project", "w-1"], "--handler, --client"),
    (["time", "handler", "check", "/nonexistent/board.yaml"], "cannot read"),
])
def test_a_time_settings_verb_with_nothing_to_send_is_refused_before_the_request(configured, capsys, argv, words):
    transport = Recorder()
    assert ctl.main(argv, transport=transport) == ctl.EXIT_FAILURE
    assert transport.calls == []
    assert words in capsys.readouterr().err


def test_handler_check_sends_the_file_and_names_it_by_its_stem(tmp_path):
    definition = tmp_path / "board.yaml"
    definition.write_text("name: board\nfields: []\n", encoding="utf-8")
    call = build("time", "handler", "check", str(definition))
    assert (call.method, call.path) == ("POST", "/api/time/handlers/check")
    assert call.body == {"name": "board", "text": "name: board\nfields: []\n"}


def test_spawn_refuses_an_unknown_effort_before_the_request(configured, capsys):
    transport = Recorder()
    with pytest.raises(SystemExit):
        ctl.main(["spawn", "develop", "issue-1", "--effort", "turbo"], transport=transport)
    assert transport.calls == []
    assert "turbo" in capsys.readouterr().err


def test_every_route_this_cli_names_is_served_by_the_app(client):
    """A wrapper's worst failure: a path that 404s, which the assistant reports
    to the operator as a broken fleet rather than as a stale client."""
    served = [
        route.path for route in client.app.routes if getattr(route, "path", None)
    ]
    patterns = [
        (path, re.compile(
            "^" + "[^/]+".join(
                re.escape(part) for part in re.split(r"\{[^}]+\}", path)
            ) + "$"
        ))
        for path in served
    ]
    for argv, _method, _path, _params, _body in ROUTE_TABLE:
        # The path the CLI builds, not the one the table declares: the table is
        # pinned against the CLI above, and this has to be pinned against the app.
        built = build(*argv).path
        assert any(pattern.match(built) for _served, pattern in patterns), (
            f"{' '.join(argv)} names {built}, which this build does not serve"
        )


def test_no_time_verb_takes_a_person():
    """D9: a name never selects the person, so the CLI offers no way to send one."""
    for verb in ("status", "start", "stop", "entries"):
        with pytest.raises(SystemExit):
            build("time", verb, "--project", "w-1", "--person", "blair")


@pytest.mark.parametrize("pair", ["task_id", "=abc123"])
def test_a_field_that_is_not_key_value_is_refused_before_the_request(pair):
    with pytest.raises(ctl.CtlError, match="key=value"):
        build("time", "start", "--project", "w-1", "--field", pair)


def test_time_with_tracking_off_passes_the_503_through(configured, client, capsys):
    failure = refused(["time", "status"], client, capsys)
    assert failure["status"] == 503
    assert failure["body"]["detail"]["code"] == "time_tracking_off"


def test_an_answer_with_neither_text_nor_an_option_is_refused_before_the_request():
    """#428: the text argument is optional now, so the CLI has to be the one to
    notice an invocation that names nothing — the route would see an empty body."""
    with pytest.raises(ctl.CtlError, match="--option"):
        build("answer", "s-1", "q-7")


def test_an_answer_with_both_text_and_an_option_is_refused_with_the_words_shown():
    """Round 2, major: this invocation used to be sent as both fields and the bus
    dropped the words. The CLI cannot know whether they name the same option — it
    never sees the question — so it refuses the pair and quotes what it would
    have discarded."""
    with pytest.raises(ctl.CtlError, match="not both") as caught:
        build("answer", "s-1", "q-7", "prep-release, but rebase first", "--option", "2")
    assert "prep-release, but rebase first" in str(caught.value)


def test_the_two_answer_verbs_are_two_routes():
    """The API index calls confusing these the one mistake that starts a
    container nobody asked for, so the CLI must not put them one flag apart."""
    live = build("answer", "s-1", "q-7", "yes")
    stopped = build("runs", "answer", RUN_KEY, "yes")
    assert live.path == "/api/sessions/s-1/ask/q-7/answer"
    assert stopped.path == "/api/runs/answer"
    assert live.path != stopped.path


BUS_ID = "20261022-194257-7-12523/000003"


def test_a_late_answer_by_full_bus_id_fails_as_the_answer_routes_409_does(configured, capsys):
    """#602: ``/comms`` takes a late answer with a 200; the answer route refuses it."""
    late = {"session": "s-1", "accepted_as": "late", "message": {"id": "b/000009"}}
    payload = refused(["answer", "s-1", BUS_ID, "yes"], Recorder(Reply(200, json.dumps(late))), capsys)
    assert payload == {"error": "late", "status": 200, "body": late}


def test_a_first_answer_by_full_bus_id_succeeds(configured, capsys):
    first = {"session": "s-1", "accepted_as": "new", "message": {"id": "b/000009"}}
    assert ok(["answer", "s-1", BUS_ID, "yes"], Recorder(Reply(200, json.dumps(first))), capsys) == first


def test_send_still_prints_a_comms_reply_as_it_arrived(configured, capsys):
    late = {"session": "s-1", "accepted_as": "late"}
    assert ok(["send", "s-1", "carry on"], Recorder(Reply(200, json.dumps(late))), capsys) == late


def test_an_omitted_flag_is_absent_from_the_body_not_null():
    """``POST /api/runs/meta`` leaves an absent field alone and clears it on
    ``""``, so a ``null`` sent for a flag nobody passed would be a different
    request."""
    body = build("runs", "meta", "set", RUN_KEY, "--title", "auth fix").body
    assert "description" not in body
    assert body["title"] == "auth fix"


ISSUE_A = "https://git.example.com/acme/widgets/-/issues/12"
ISSUE_B = "https://git.example.com/acme/widgets/-/merge_requests/7"


def test_runs_meta_set_issue_builds_the_list_in_order():
    body = build("runs", "meta", "set", RUN_KEY, "--issue", ISSUE_A, "--issue", ISSUE_B).body
    assert body["issues"] == [ISSUE_A, ISSUE_B]
    assert "title" not in body and "description" not in body


def test_runs_meta_set_clear_issues_sends_an_empty_list():
    assert build("runs", "meta", "set", RUN_KEY, "--clear-issues").body["issues"] == []


def test_runs_meta_set_refuses_issue_and_clear_issues_together():
    with pytest.raises(ctl.CtlError, match="--clear-issues"):
        build("runs", "meta", "set", RUN_KEY, "--issue", ISSUE_A, "--clear-issues")


def test_runs_meta_set_without_issue_flags_sends_no_issues_key():
    assert "issues" not in build("runs", "meta", "set", RUN_KEY, "--title", "x").body


def test_time_start_answers_a_prompt_without_a_project():
    call = build("time", "start", "--prompt", "7", "--field", "task_id=abc123")
    assert call.body == {"prompt": 7, "fields": {"task_id": "abc123"}}


def test_time_start_needs_a_project_or_a_prompt():
    with pytest.raises(ctl.CtlError, match="--prompt"):
        build("time", "start", "--title", "x")


def test_a_run_key_keeps_a_project_that_contains_a_slash():
    """A project is ``group/subgroup``: the middle is everything between the
    first segment and the last, which is what makes the key the fleet view's own
    string rather than a shape only this CLI accepts."""
    body = build("runs", "forget", "git.example.com/a/b/c/the-slug").body
    assert body == {"host": "git.example.com", "project": "a/b/c",
                    "slug": "the-slug"}


UID = "e" * 32


def test_a_uid_last_segment_becomes_the_uid_field():
    """A schema-2 run's key is ``host/project/<uid>`` (spec §6.1), and the
    routes address its record by ``uid`` — a slug field holding a uid would
    name a group that does not exist."""
    body = build("runs", "forget", f"gitlab.example.com/agents/global/{UID}").body
    assert body == {"host": "gitlab.example.com", "project": "agents/global",
                    "uid": UID}


@pytest.mark.parametrize("segment", [
    "E" * 32,          # upper case is not the uid grammar
    "e" * 31,          # one short
    "develop-141",
])
def test_anything_else_in_the_last_segment_stays_a_slug(segment):
    body = build("runs", "forget", f"gitlab.example.com/agents/global/{segment}").body
    assert body == {"host": "gitlab.example.com", "project": "agents/global",
                    "slug": segment}


def test_the_related_run_takes_a_uid_too():
    body = build("runs", "relate", RUN_KEY, f"gitlab.example.com/agents/global/{UID}").body
    assert body["related"] == {"host": "gitlab.example.com", "project": "agents/global",
                               "uid": UID}


def test_the_uid_grammar_is_the_index_s_own():
    """Spelled in ``ctl`` to keep its imports off the platform's state modules,
    so the copy is pinned here."""
    from lmer_platform import runs

    assert ctl.UID_RE.pattern == runs.UID_RE.pattern
    assert ctl.UID_RE.match(UID + "\n") is None, "a trailing newline is not a uid"


def test_the_run_key_help_names_both_last_segments(configured, capsys):
    with pytest.raises(SystemExit):
        ctl.main(["runs", "forget", "--help"], transport=Recorder())
    assert "host/project/<slug|uid>" in capsys.readouterr().out


def test_a_uid_key_round_trips_through_meta(configured, client, platform_root, capsys):
    from lmer_platform import runs

    runs.track("gitlab.example.com", "agents/global", "chat", uid=UID)
    key = f"gitlab.example.com/agents/global/{UID}"

    ok(["runs", "meta", "set", key, "--title", "one launch"], client, capsys)
    read = ok(["runs", "meta", "get", key], client, capsys)

    assert read["meta"]["title"] == "one launch"
    assert read["run"]["uid"] == UID


def test_a_key_that_cannot_name_a_run_is_refused_before_any_request(
    configured, capsys
):
    """Argument shape, not validation: three parts is what it takes to build the
    body at all. Whether the run exists is the daemon's answer."""
    recorder = Recorder()
    payload = refused(["runs", "forget", "just-a-slug"], recorder, capsys)
    assert payload["error"] == "configuration"
    assert "host/project/slug" in payload["detail"]
    assert recorder.calls == [], "a malformed key still reached the network"


def test_a_group_named_without_its_verb_prints_usage(configured, capsys):
    code, out, err = run(["runs"], Recorder(), capsys)
    assert code == ctl.EXIT_FAILURE
    assert out == ""
    assert "usage" in err.lower()


# --- end to end against the real app ----------------------------------------

def test_the_fleet_view_is_printed_as_the_daemon_sent_it(
    configured, client, capsys
):
    payload = ok(["status"], client, capsys)
    assert payload["totals"] == {"runs": 0, "live": 0, "attention": 0}


def test_spawn_sends_the_flags_it_was_given(
    configured, client, platform_root, monkeypatch, capsys
):
    from lmer_platform import spawn as spawn_mod

    captured = {}

    def fake_spawn(config, request, kind="worker"):
        captured["request"] = request
        return spawn_mod.SpawnResult(
            session_id="s-1", pid=4242,
            log_path=platform_root / "logs" / "s-1.log",
            host="gitlab.example.com", project="agents/global",
            slug="develop-141", command=["lmer", "develop", "issue-141"],
        )

    monkeypatch.setattr(api, "spawn_session", fake_spawn)
    payload = ok(
        ["spawn", "develop", "issue-141", "--title", "auth rate-limit fix",
         "--preset", "sol"],
        client, capsys,
    )

    assert payload["session_id"] == "s-1"
    assert captured["request"].title == "auth rate-limit fix"
    assert captured["request"].preset == "sol"
    assert captured["request"].description is None


def test_the_concurrency_cap_is_passed_through_with_its_numbers(
    configured, client, platform_root, monkeypatch, capsys
):
    """A 429 is an answer the assistant relays, so the numbers have to survive
    the trip — and nothing here may retry it."""
    from lmer_platform import spawn as spawn_mod

    def at_cap(config, request, kind="worker"):
        raise spawn_mod.CapacityError("concurrency cap reached: 4/4 sessions")

    monkeypatch.setattr(api, "spawn_session", at_cap)
    payload = refused(["spawn", "develop", "issue-141"], client, capsys)

    assert payload["error"] == "http"
    assert payload["status"] == 429
    assert "4/4" in payload["body"]["detail"]


def test_a_sessions_open_questions_are_read_over_its_own_route(
    configured, client, platform_root, capsys
):
    """``questions`` is how the id that ``answer`` needs is found, so the pair is
    only usable if this one comes back with it."""
    session_id = registered_session()
    question = protocol.post_question(
        ask.prepare_ask_dir(session_id), "which branch?"
    )

    payload = ok(["questions", session_id], client, capsys)

    assert [entry["id"] for entry in payload["entries"]] == [question.id]


def test_a_channel_whose_session_is_gone_passes_the_410_through(
    configured, client, platform_root, capsys
):
    """The daemon's own permanent-failure status, unchanged: the refusal points
    at resuming the run, and inventing a code here would hide that."""
    session_id = registered_session(pid=999999999)
    question = protocol.post_question(
        ask.prepare_ask_dir(session_id), "which branch?"
    )

    payload = refused(
        ["answer", session_id, question.id, "prep-release"], client, capsys
    )

    assert payload["status"] == 410
    assert "resume" in payload["body"]["detail"].lower()


def test_typing_into_a_session_that_never_existed_passes_the_404_through(
    configured, client, platform_root, capsys
):
    payload = refused(["send", "s-nope", "carry on"], client, capsys)
    assert payload["status"] == 404


def test_send_refuses_a_slash_command_and_names_the_verb_that_runs_it(
    configured, client, platform_root, capsys
):
    """`send` carried live slash commands before the unified channel. A message
    is relayed tagged now and the tag takes column one, so `/followup` would
    reach the harness as prose — silently, on the assistant's main steering
    path."""
    payload = refused(["send", "s-1", "/followup"], client, capsys)
    assert payload.get("status") != 200
    message = json.dumps(payload)
    assert "lmer-ctl command" in message and "prose" in message


def test_a_run_key_round_trips_through_adopt_and_meta(
    configured, client, platform_root, capsys
):
    """One key in, three fields out, twice — once in a body and once in a query
    string, which are the two shapes the run-keyed routes take."""
    adopted = ok(["runs", "adopt", RUN_KEY], client, capsys)
    assert adopted["tracked"]["project"] == "agents/global"

    ok(["runs", "meta", "set", RUN_KEY, "--title", "auth rate-limit fix"],
       client, capsys)
    read = ok(["runs", "meta", "get", RUN_KEY], client, capsys)
    assert read["meta"]["title"] == "auth rate-limit fix"
    assert read["run"] == RUN_FIELDS


def test_relating_two_runs_sends_the_nested_run_object(
    configured, client, platform_root, capsys
):
    related = ok(["runs", "relate", RUN_KEY, OTHER_KEY], client, capsys)
    assert related["created"] is True

    listed = ok(["runs", "relations", RUN_KEY], client, capsys)
    assert [entry["slug"] for entry in listed["relations"]] == ["review-mr-163"]


def test_taking_the_spool_is_the_post_the_route_wants(
    configured, client, platform_root, capsys
):
    """A body-less POST still has to arrive as one — an empty spool is a 200 and
    ``[]``, which is most calls."""
    payload = ok(["pending", "take"], client, capsys)
    assert payload == {"pending": [], "count": 0}


def test_standing_orders_can_be_written_from_stdin(
    configured, client, platform_root, monkeypatch, capsys
):
    """The document is multi-line and the shell eats backticks, so ``-`` is the
    form the taskdef points at."""
    import io

    document = "always spawn reviewers with `sol`\nnever wind a session down\n"
    monkeypatch.setattr("sys.stdin", io.StringIO(document))

    stored = ok(["orders", "set", "-"], client, capsys)
    assert stored["instructions"] == document.strip()

    read = ok(["orders", "get"], client, capsys)
    assert read["instructions"] == document.strip()


# --- service slots (issue #245) ----------------------------------------------

def test_spawn_reaches_a_slot_the_way_the_browser_does(
    configured, client, platform_root, monkeypatch, capsys
):
    """One flag, so the assistant and the operator's shell get the same surface
    the fleet view has."""
    from lmer_platform import spawn as spawn_mod

    captured = {}

    def fake_spawn(config, request, kind="worker"):
        captured["request"] = request
        return spawn_mod.SpawnResult(
            session_id="s-1", pid=4242,
            log_path=platform_root / "logs" / "s-1.log",
            host="gitlab.example.com", project="agents/global",
            slug="develop-245", command=["lmer", "develop", "issue-245"],
        )

    monkeypatch.setattr(api, "spawn_session", fake_spawn)
    payload = ok(
        ["spawn", "develop", "issue-245", "--slot", "webapp"], client, capsys
    )

    assert payload["session_id"] == "s-1"
    assert captured["request"].slot == "webapp"
    assert captured["request"].preset is None, (
        "the slot supplies the preset; ctl must not invent one"
    )


def test_a_spawn_naming_no_slot_omits_the_field(
    configured, client, platform_root, monkeypatch, capsys
):
    from lmer_platform import spawn as spawn_mod

    captured = {}

    def fake_spawn(config, request, kind="worker"):
        captured["request"] = request
        return spawn_mod.SpawnResult(
            session_id="s-1", pid=4242,
            log_path=platform_root / "logs" / "s-1.log",
            host="gitlab.example.com", project="agents/global",
            slug="develop-1", command=["lmer", "develop", "issue-1"],
        )

    monkeypatch.setattr(api, "spawn_session", fake_spawn)
    ok(["spawn", "develop", "issue-1"], client, capsys)

    assert captured["request"].slot is None


def test_an_occupied_slot_comes_back_as_a_409_the_assistant_can_relay(
    configured, client, platform_root, monkeypatch, capsys
):
    """Like the cap's 429: an answer to relay, never something to retry."""
    from lmer_platform import spawn as spawn_mod

    def occupied(config, request, kind="worker"):
        raise spawn_mod.SlotOccupied(
            "service slot 'webapp' is already held by session s-7"
        )

    monkeypatch.setattr(api, "spawn_session", occupied)
    payload = refused(
        ["spawn", "develop", "issue-245", "--slot", "webapp"], client, capsys
    )

    assert payload["status"] == 409
    assert "s-7" in payload["body"]["detail"]


@pytest.mark.parametrize("text", ["/tmp/build.log has the traceback", "/tmp/build.log", "/followup please explain"])
def test_send_accepts_path_and_slash_leading_prose(text):
    import argparse
    call = ctl._call_send(argparse.Namespace(text=text, session="s-1", no_newline=False))
    assert call.body == {"kind": "message", "text": text}


def test_spawn_accepts_repeatable_thread_targets():
    links = ["https://team.slack.com/archives/C1/p1700000000000001", "https://matrix.to/#/!room:example.org/$root"]
    call = build("spawn", "develop", "issue", "--target-thread", links[0], "--target-thread", links[1])
    assert call.body == {"taskdef": "develop", "target": "issue", "targets": links}
    assert "targets" not in build("spawn", "develop", "issue").body


def test_send_declares_a_scope_only_when_given():
    call = build("send", "s-1", "address the review", "--scope", "steer,confirm")
    assert call.body == {"kind": "message", "text": "address the review", "scope": "steer,confirm"}
    assert "scope" not in build("send", "s-1", "fyi").body
    with pytest.raises(ctl.CtlError, match="raw keystrokes"):
        build("send", "s-1", "1", "--no-newline", "--scope", "confirm")


def test_spawn_sends_a_scope_override_or_its_deprecated_level_alias():
    call = build("spawn", "develop", "issue", "--supervisor-scopes", "answer,steer")
    assert call.body["supervisor_scopes"] == "answer,steer"
    assert build("spawn", "develop", "issue", "--supervisor-scopes", "").body["supervisor_scopes"] == ""
    assert build("spawn", "develop", "issue", "--supervisor-authority", "approvals").body["supervisor_authority"] == "approvals"
    plain = build("spawn", "develop", "issue").body
    assert "supervisor_scopes" not in plain and "supervisor_authority" not in plain
    with pytest.raises(SystemExit):
        build("spawn", "develop", "issue", "--supervisor-scopes", "answer", "--supervisor-authority", "full")


class Script:
    """A transport answering each request with the next reply; the last repeats."""

    def __init__(self, *replies):
        self.replies, self.calls = replies, []

    def request(self, method, url, **_kwargs):
        self.calls.append((method, url))
        return self.replies[min(len(self.calls), len(self.replies)) - 1]


RATE_LIMITED = {"code": "thread_check_rate_limited", "message": "cannot check who holds it", "retryable": True}
#: The app-wide 503 for a busy projects database, after the launch may have happened.
STATE_BUSY = {"code": "state_busy", "message": "The project state is busy.", "retryable": False}


@dataclass
class Limited:
    """A 503 as the daemon sends it for a rate-limited thread check, or another *detail*."""

    retry_after: str = "5"
    detail: object = None
    status_code: int = 503

    @property
    def text(self):
        return json.dumps({"detail": RATE_LIMITED if self.detail is None else self.detail})

    @property
    def headers(self):
        return {} if self.retry_after is None else {"retry-after": self.retry_after}


@pytest.mark.parametrize("replies, slept, calls, extra", [
    # Waited out, then started: the reply is the launch's.
    ([Limited("2"), Reply(201, '{"session_id": "s"}')], [2.0], 2, None),
    # The budget is the whole spawn's, checked before each wait.
    ([Limited("10")], [10.0, 10.0], 3, {"attempts": 3, "elapsed_seconds": 20.0}),
    # The calls are bounded, and Retry-After 0 still leaves a gap.
    ([Limited("0")], [1.0, 1.0, 1.0], ctl.SPAWN_ATTEMPTS, {"attempts": 4, "elapsed_seconds": 3.0}),
    # A wait that cannot end inside the budget is not started.
    ([Limited("40")], [], 1, None),
    # Not a rate limit: a 503 without Retry-After, a held thread, a bad one.
    ([Limited(None)], [], 1, None),
    ([Limited("soon")], [], 1, None),
    # The daemon's busy-state 503 also carries Retry-After, but the launch may
    # have happened: resending it could start a second session.
    ([Limited("1", STATE_BUSY), Reply(201, '{"session_id": "s"}')], [], 1, None),
    ([Limited("1", {**STATE_BUSY, "retryable": True})], [], 1, None),
    ([Limited("1", {**RATE_LIMITED, "retryable": False})], [], 1, None),
    ([Limited("1", "cannot check who holds it")], [], 1, None),
    ([Reply(409, '{"detail": "connected to another run"}')], [], 1, None),
])
def test_spawn_resends_a_rate_limited_launch_within_its_budget(configured, monkeypatch, capsys, replies, slept, calls, extra):
    now, waits = [0.0], []
    monkeypatch.setattr(ctl, "_clock", lambda: now[0])
    monkeypatch.setattr(ctl, "_sleep", lambda seconds: (waits.append(seconds), now.__setitem__(0, now[0] + seconds)))
    transport = Script(*replies)

    code, out, err = run(["spawn", "develop", "issue", "--target-thread",
                          "https://team.slack.com/archives/C1/p1700000000000001"], transport, capsys)

    assert (waits, len(transport.calls)) == (slept, calls)
    assert set(transport.calls) == {("POST", f"{BASE_URL}/api/sessions")}
    last = replies[min(calls, len(replies)) - 1]
    if last.status_code == 201:
        assert (code, json.loads(out)) == (0, {"session_id": "s"})
    else:
        failure = json.loads(err)
        assert code == ctl.EXIT_FAILURE and failure["status"] == last.status_code
        assert {key: failure[key] for key in ("attempts", "elapsed_seconds") if key in failure} == (extra or {})


def test_only_spawn_resends_a_503(configured, monkeypatch, capsys):
    """Every other verb reports a rate-limited thread check's 503 as it came."""
    monkeypatch.setattr(ctl, "_sleep", lambda seconds: pytest.fail(f"slept {seconds}s"))
    transport = Script(Limited("1"), Reply())

    code, _out, err = run(["runs", "forget", RUN_KEY], transport, capsys)

    assert (code, len(transport.calls)) == (ctl.EXIT_FAILURE, 1)
    assert "attempts" not in json.loads(err)


def test_the_spawn_wait_is_the_daemon_s_own():
    """Spelled in ``ctl`` to keep its imports off the spawn stack, so pinned here."""
    from lmer_platform import spawn

    assert (ctl.SPAWN_WAIT_SECONDS, ctl.SPAWN_ATTEMPTS, ctl.SPAWN_MIN_PAUSE_SECONDS) == (
        spawn.THREAD_CHECK_WAIT_SECONDS, spawn.THREAD_CHECK_ATTEMPTS, spawn.THREAD_CHECK_MIN_PAUSE_SECONDS)
    assert ctl.THREAD_CHECK_RATE_LIMITED == api.THREAD_CHECK_RATE_LIMITED == RATE_LIMITED["code"]


# --- rotate: the one verb that is two calls (issue #446) -----------------------
#
# Self-rotation is the assistant ending its own context window, so what these pin
# is the order (the note is stored before anything can refuse the rotation), the
# three ways the note can arrive, and that a refusal stops the sequence rather
# than being pressed past.

def test_rotate_writes_the_handover_before_it_rotates():
    calls = build("rotate", "--handoff", "two runs in flight, one merge request open")
    assert [(call.method, call.path) for call in calls] == [
        ("POST", "/api/assistant/handoff"),
        ("POST", "/api/assistant/rotate"),
    ]
    assert calls[0].body == {"handoff": "two runs in flight, one merge request open"}
    assert calls[1].body == {}, (
        "the note is already stored; sending it twice would make the rotate the "
        "writer of a document the handoff route already owns"
    )


def test_rotate_without_a_note_carries_the_recorded_one_forward():
    calls = build("rotate")
    assert [(call.method, call.path) for call in calls] == [
        ("POST", "/api/assistant/rotate"),
    ]


def test_rotate_reads_the_note_from_stdin(monkeypatch):
    monkeypatch.setattr("sys.stdin", io.StringIO("a note with `backticks` and $HOME"))
    calls = build("rotate", "--handoff", "-")
    assert calls[0].body == {"handoff": "a note with `backticks` and $HOME"}


def test_rotate_reads_the_note_from_a_file(tmp_path):
    note = tmp_path / "handover.md"
    note.write_text("what is in flight\nwhat I promised", encoding="utf-8")
    calls = build("rotate", "--handoff-file", str(note))
    assert calls[0].body == {"handoff": "what is in flight\nwhat I promised"}


def test_rotate_refuses_an_unreadable_note_before_any_request(tmp_path):
    with pytest.raises(ctl.CtlError) as excinfo:
        build("rotate", "--handoff-file", str(tmp_path / "missing.md"))
    assert "handover note" in str(excinfo.value)


def test_both_of_rotates_routes_are_served_by_the_app(client):
    served = {
        route.path for route in client.app.routes if getattr(route, "path", None)
    }
    for call in build("rotate", "--handoff", "x"):
        assert call.path in served


def test_rotate_issues_both_calls_in_order(configured, capsys):
    recorder = Recorder()
    ok(["rotate", "--handoff", "the fleet is quiet"], recorder, capsys)
    assert [(call["method"], call["url"]) for call in recorder.calls] == [
        ("POST", f"{BASE_URL}/api/assistant/handoff"),
        ("POST", f"{BASE_URL}/api/assistant/rotate"),
    ]


def test_a_refused_handoff_stops_the_rotation(configured, capsys):
    """The precondition the daemon just declined is the successor's whole
    briefing. Rotating anyway would end this context window and leave the next one
    with a note nobody could write."""
    recorder = Recorder(reply=Reply(status_code=400, text='{"detail": "too long"}'))
    body = refused(["rotate", "--handoff", "x" * 10], recorder, capsys)
    assert len(recorder.calls) == 1, "the rotate must not have been attempted"
    assert body["status"] == 400


def test_a_rotate_that_never_answers_is_reported_as_unreachable(
    configured, capsys
):
    """What a *successful* self-rotation looks like from inside the container the
    daemon just ended. The CLI claims nothing about it: a dropped connection is
    equally consistent with a daemon that died, and the receipt an agent is told
    to read is its successor's generation on `me`."""
    class _Dropped:
        def request(self, method, url, **kwargs):
            if url.endswith("/api/assistant/rotate"):
                raise ctl.TransportError("connection reset by peer")
            return Reply()

    body = refused(["rotate", "--handoff", "going now"], _Dropped(), capsys)
    assert body["error"]


def test_the_help_says_the_call_does_not_return():
    """The one fact an agent cannot discover by experiment: by the time the
    connection drops there is nobody left in this container to read the error."""
    parser = ctl.create_parser()
    help_text = parser.format_help()
    assert "rotate" in help_text
    rotate = [
        action for action in parser._subparsers._group_actions[0].choices.items()
        if action[0] == "rotate"
    ][0][1]
    text = rotate.format_help()
    assert "DOES NOT RETURN" in text
    assert "breakpoint" in text


def test_task_add_reads_a_description_file_and_refuses_both_sources(tmp_path):
    body = tmp_path / "body.md"
    body.write_text("Merging closes `#34`.\n")
    call = build("task", "add", "Merge !12", "--description-file", str(body))
    assert call.body == {"title": "Merge !12", "description": "Merging closes `#34`.\n"}
    with pytest.raises(SystemExit):
        build("task", "add", "Merge !12", "--description", "x", "--description-file", str(body))


def test_track_and_no_track_cannot_be_given_together(configured, capsys):
    transport = Recorder()
    with pytest.raises(SystemExit):
        ctl.main(["time", "person", "set", "sam", "--track", "--no-track"], transport=transport)
    assert transport.calls == []
