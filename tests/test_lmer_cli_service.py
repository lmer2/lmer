"""Tests for lmer_cli.service module."""

import http.server
import json
import os
import socketserver
import threading
from unittest.mock import MagicMock, patch

import pytest

from lmer_cli.service import (
    COMPOSE_PROJECT_LABEL,
    COMPOSE_SERVICE_LABEL,
    RunningContainer,
    ServiceError,
    ServiceMember,
    _podman_socket_path,
    describe_members,
    inspect_container_workdir,
    list_running_containers,
    member_names,
    member_of,
    resolve_container,
    resolve_group,
)


def _ps_result(stdout: str, returncode: int = 0, stderr: str = "") -> MagicMock:
    """Helper: build a MagicMock subprocess result."""
    r = MagicMock()
    r.returncode = returncode
    r.stdout = stdout
    r.stderr = stderr
    return r


def _ps_row(
    cid: str, name: str, labels: dict[str, str] | None = None
) -> dict:
    """Helper: build one container entry shaped like `podman ps --format json`."""
    return {"Id": cid, "Names": [name], "Labels": labels or {}}


def _ps_json_result(
    rows: list[dict], returncode: int = 0, stderr: str = ""
) -> MagicMock:
    """Helper: build a MagicMock `podman ps --format json` subprocess result."""
    return _ps_result(json.dumps(rows), returncode=returncode, stderr=stderr)


class _CliFallbackMixin:
    """Force the CLI subprocess path so tests never probe a host socket."""

    @pytest.fixture(autouse=True)
    def _disable_host_socket(self, monkeypatch):
        monkeypatch.setattr("lmer_cli.service._podman_socket_path", lambda runtime: None)


class TestResolveContainer(_CliFallbackMixin):
    """Tests for resolve_container."""

    def test_label_match_wins_first(self):
        """Compose label match wins in a single snapshot query."""
        ps = _ps_json_result([
            _ps_row("zzz999", "other-container"),
            _ps_row(
                "abc123def456",
                "myappdev-myapp-1",
                {COMPOSE_SERVICE_LABEL: "myapp"},
            ),
        ])
        with patch("lmer_cli.service.subprocess.run", side_effect=[ps]) as m:
            cid = resolve_container("podman", "myapp")
        assert cid == "abc123def456"
        assert len(m.call_args_list) == 1
        assert m.call_args_list[0].args[0] == ["podman", "ps", "--format", "json"]

    def test_falls_back_to_exact_name_when_no_label_match(self):
        """When no compose-label container exists, exact name match is used."""
        ps = _ps_json_result([_ps_row("abc123def456", "my-service")])
        with patch("lmer_cli.service.subprocess.run", side_effect=[ps]) as m:
            cid = resolve_container("podman", "my-service")
        assert cid == "abc123def456"
        assert len(m.call_args_list) == 1

    def test_substring_match_is_ignored(self):
        """Substring-collision regression: with --service myapp and no compose
        label, names containing 'myapp' do not match; only exact equality does."""
        ps = _ps_json_result([
            _ps_row("bfa20c97f890", "myappdev-database-1"),
            _ps_row("06f9080e172f", "myappdev-myapp-1"),
        ])
        with patch("lmer_cli.service.subprocess.run", side_effect=[ps]) as m:
            with pytest.raises(ServiceError) as exc:
                resolve_container("podman", "myapp")
        assert "No running container matched" in str(exc.value)
        assert "myappdev-myapp-1" in str(exc.value)
        assert len(m.call_args_list) == 1

    def test_label_match_with_multiple_containers_errors(self):
        """If the compose service has scaled replicas, refuse to pick one."""
        ps = _ps_json_result([
            _ps_row("aaaaaaaaaaaa", "proj-svc-1", {COMPOSE_SERVICE_LABEL: "svc"}),
            _ps_row("bbbbbbbbbbbb", "proj-svc-2", {COMPOSE_SERVICE_LABEL: "svc"}),
        ])
        with patch("lmer_cli.service.subprocess.run", side_effect=[ps]) as m:
            with pytest.raises(
                ServiceError, match="Multiple containers share compose service"
            ):
                resolve_container("podman", "svc")
        assert len(m.call_args_list) == 1

    def test_raises_on_no_match(self):
        ps = _ps_json_result([_ps_row("ccc333", "other-container")])
        with patch("lmer_cli.service.subprocess.run", side_effect=[ps]) as m:
            with pytest.raises(ServiceError) as exc:
                resolve_container("podman", "nonexistent")
        assert "No running container matched" in str(exc.value)
        assert "other-container" in str(exc.value)
        assert len(m.call_args_list) == 1

    def test_no_extra_subprocess_when_announce_false(self):
        """A silent poll miss must not pay any follow-up subprocess."""
        ps = _ps_json_result([])
        with patch("lmer_cli.service.subprocess.run", side_effect=[ps]) as m:
            with pytest.raises(ServiceError, match="No containers are currently running"):
                resolve_container("podman", "missing", announce=False)
        assert len(m.call_args_list) == 1

    def test_raises_on_runtime_failure(self):
        with patch(
            "lmer_cli.service.subprocess.run",
            side_effect=FileNotFoundError("not found"),
        ):
            with pytest.raises(ServiceError, match="Failed to query"):
                resolve_container("podman", "svc")

    def test_raises_on_nonzero_return(self):
        err = _ps_result("", returncode=1, stderr="permission denied")
        with patch("lmer_cli.service.subprocess.run", return_value=err):
            with pytest.raises(ServiceError, match="permission denied"):
                resolve_container("podman", "svc")


class TestInspectContainerWorkdir:
    """Tests for inspect_container_workdir."""

    def test_returns_workdir(self):
        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = "/app\n"
        with patch("lmer_cli.service.subprocess.run", return_value=mock_result):
            assert inspect_container_workdir("podman", "abc123") == "/app"

    def test_returns_fallback_on_empty(self):
        mock_result = MagicMock()
        mock_result.returncode = 0
        mock_result.stdout = ""
        with patch("lmer_cli.service.subprocess.run", return_value=mock_result):
            assert inspect_container_workdir("podman", "abc123") == "/"

    def test_returns_fallback_on_error(self):
        with patch("lmer_cli.service.subprocess.run", side_effect=Exception("fail")):
            assert inspect_container_workdir("podman", "abc123") == "/"


def _inspect_result(rows: list[tuple[str, str, str, str]]) -> MagicMock:
    """Helper: an `inspect --format` result, one tab-joined row per container."""
    return _ps_result(
        "".join("\t".join(row) + "\n" for row in rows)
    )


class TestResolveGroup(_CliFallbackMixin):
    """Tests for resolve_group — the compose project *is* the group (#312)."""

    def test_members_come_from_the_project_label(self):
        """One ps snapshot, one inspect over every matched id."""
        ps = _ps_json_result([
            _ps_row("aaa111", "stack-web-1", {
                COMPOSE_PROJECT_LABEL: "stack", COMPOSE_SERVICE_LABEL: "web",
            }),
            _ps_row("bbb222", "stack-db-1", {
                COMPOSE_PROJECT_LABEL: "stack", COMPOSE_SERVICE_LABEL: "db",
            }),
        ])
        inspect = _inspect_result([
            ("aaa111", "/stack-web-1", "/srv/app",
             '{"com.docker.compose.service":"web",'
             '"com.docker.compose.project":"stack"}'),
            ("bbb222", "/stack-db-1", "/",
             '{"com.docker.compose.service":"db",'
             '"com.docker.compose.project":"stack"}'),
        ])
        with patch(
            "lmer_cli.service.subprocess.run", side_effect=[ps, inspect]
        ) as m:
            members = resolve_group("podman", "stack", announce=False)

        assert [m_.service for m_ in members] == ["db", "web"]  # sorted by service
        assert members[1].container_id == "aaa111"
        assert members[1].container_name == "stack-web-1"  # leading slash stripped
        assert members[1].workdir == "/srv/app"
        assert m.call_args_list[0].args[0] == ["podman", "ps", "--format", "json"]
        # Every member inspected in one call, not one call each.
        assert m.call_args_list[1].args[0][:2] == ["podman", "inspect"]
        assert len(m.call_args_list) == 2

    def test_twelve_members_still_cost_two_calls(self):
        """Member count must not become a call count."""
        ps = _ps_json_result([
            _ps_row(f"id{n:02d}", f"stack-svc{n:02d}-1", {
                COMPOSE_PROJECT_LABEL: "stack",
                COMPOSE_SERVICE_LABEL: f"svc{n:02d}",
            })
            for n in range(12)
        ])
        inspect = _inspect_result([
            (f"id{n:02d}", f"/stack-svc{n:02d}-1", "/app",
             f'{{"com.docker.compose.service":"svc{n:02d}"}}')
            for n in range(12)
        ])
        with patch(
            "lmer_cli.service.subprocess.run", side_effect=[ps, inspect]
        ) as m:
            members = resolve_group("podman", "stack", announce=False)

        assert len(members) == 12
        assert len(m.call_args_list) == 2

    def test_include_workdir_false_costs_one_call_without_inspect(self):
        """Polling only needs service + container names, so it skips inspect."""
        ps = _ps_json_result([
            _ps_row("aaa111", "stack-web-1", {
                COMPOSE_PROJECT_LABEL: "stack", COMPOSE_SERVICE_LABEL: "web",
            }),
            _ps_row("bbb222", "stack-db-1", {
                COMPOSE_PROJECT_LABEL: "stack", COMPOSE_SERVICE_LABEL: "db",
            }),
        ])
        with patch("lmer_cli.service.subprocess.run", side_effect=[ps]) as m:
            members = resolve_group(
                "podman", "stack", announce=False, include_workdir=False
            )

        assert [m_.service for m_ in members] == ["db", "web"]
        assert all(m_.workdir is None for m_ in members)
        assert len(m.call_args_list) == 1

    def test_member_without_a_service_label_is_keyed_by_container_name(self):
        """A container run into the project by hand is still reachable."""
        ps = _ps_json_result([
            _ps_row("ccc333", "stray", {COMPOSE_PROJECT_LABEL: "stack"}),
        ])
        inspect = _inspect_result([
            ("ccc333", "/stray", "", '{"com.docker.compose.project":"stack"}'),
        ])
        with patch("lmer_cli.service.subprocess.run", side_effect=[ps, inspect]):
            members = resolve_group("podman", "stack", announce=False)

        assert members[0].service == "stray"
        assert members[0].workdir == "/"  # empty WorkingDir falls back

    def test_unparseable_labels_do_not_drop_the_member(self):
        """One broken labels blob must not take the listing down with it."""
        ps = _ps_json_result([
            _ps_row("ddd444", "stack-web-1", {COMPOSE_PROJECT_LABEL: "stack"}),
        ])
        inspect = _inspect_result([("ddd444", "/stack-web-1", "/app", "not-json")])
        with patch("lmer_cli.service.subprocess.run", side_effect=[ps, inspect]):
            members = resolve_group("podman", "stack", announce=False)

        assert [m_.service for m_ in members] == ["stack-web-1"]

    def test_empty_project_errors_and_names_the_running_projects(self):
        """A typo'd project gets the running project list from the same snapshot."""
        ps = _ps_json_result([
            _ps_row("eee555", "other-web-1", {COMPOSE_PROJECT_LABEL: "other"}),
        ])
        with patch("lmer_cli.service.subprocess.run", side_effect=[ps]) as m:
            with pytest.raises(ServiceError) as exc:
                resolve_group("podman", "stcak", announce=False)

        assert "stcak" in str(exc.value)
        assert "other" in str(exc.value)
        assert len(m.call_args_list) == 1

    def test_inspect_failure_with_no_usable_row_is_a_service_error(self):
        """Both id spellings tried (see _ID_FIELDS), then it is an error."""
        ps = _ps_json_result([
            _ps_row("aaa111", "stack-web-1", {COMPOSE_PROJECT_LABEL: "stack"}),
        ])
        failed = _ps_result("", returncode=1, stderr="no such object")
        with patch(
            "lmer_cli.service.subprocess.run",
            side_effect=[ps, failed, failed],
        ) as m:
            with pytest.raises(ServiceError, match="no such object"):
                resolve_group("podman", "stack", announce=False)
        templates = [
            call.args[0][-1] for call in m.call_args_list[1:]
        ]
        assert templates[0].startswith("{{.ID}}")
        assert templates[1].startswith("{{.Id}}")


class TestMemberOf:
    """Tests for member_of — membership is checked against the resolved group."""

    def _members(self) -> list:
        return [
            ServiceMember("web", "aaa111", "stack-web-1", "/srv/app"),
            ServiceMember("db", "bbb222", "stack-db-1", "/"),
        ]

    def test_returns_the_named_member(self):
        assert member_of(self._members(), "web").container_id == "aaa111"

    def test_non_member_errors_with_the_member_list(self):
        with pytest.raises(ServiceError) as exc:
            member_of(self._members(), "cache")
        assert "cache" in str(exc.value)
        assert "web" in str(exc.value) and "db" in str(exc.value)


class TestScaledServices(_CliFallbackMixin):
    """A scaled service: one declared name, several running containers."""

    def _scaled(self):
        ps = _ps_json_result([
            _ps_row("aaa111", "stack-web-1", {
                COMPOSE_PROJECT_LABEL: "stack", COMPOSE_SERVICE_LABEL: "web",
            }),
            _ps_row("bbb222", "stack-web-2", {
                COMPOSE_PROJECT_LABEL: "stack", COMPOSE_SERVICE_LABEL: "web",
            }),
            _ps_row("ccc333", "stack-db-1", {
                COMPOSE_PROJECT_LABEL: "stack", COMPOSE_SERVICE_LABEL: "db",
            }),
        ])
        inspect = _inspect_result([
            ("aaa111", "/stack-web-1", "/app",
             '{"com.docker.compose.service":"web"}'),
            ("bbb222", "/stack-web-2", "/app",
             '{"com.docker.compose.service":"web"}'),
            ("ccc333", "/stack-db-1", "/",
             '{"com.docker.compose.service":"db"}'),
        ])
        return ps, inspect

    def _members(self):
        ps, inspect = self._scaled()
        with patch("lmer_cli.service.subprocess.run", side_effect=[ps, inspect]):
            return resolve_group("podman", "stack", announce=False)

    def test_the_service_name_does_not_depend_on_the_replica_count(self):
        """The name a member is addressed by must not move when a sibling stops:
        a group session records these names, and a name that changed under it
        would leave the container it holds reading free to the slot gate."""
        assert [m.service for m in self._members()] == ["db", "web", "web"]

    def test_a_scaled_service_name_is_refused_as_ambiguous(self):
        """resolve_container's answer for the same ambiguity: nobody asked for
        *that* replica."""
        with pytest.raises(ServiceError, match="2 running replicas"):
            member_of(self._members(), "web")

    def test_a_replica_is_addressed_by_its_container_name(self):
        assert member_of(self._members(), "stack-web-2").container_id == "bbb222"

    def test_an_unscaled_service_resolves_by_its_service_name(self):
        assert member_of(self._members(), "db").container_id == "ccc333"

    def test_the_listing_names_the_replicas(self):
        assert describe_members(self._members()) == [
            "db", "web (2 replicas: stack-web-1, stack-web-2)",
        ]

    def test_recorded_names_cover_both_spellings(self):
        """What a group session holds: a slot preset may name either spelling."""
        assert member_names(self._members()) == [
            "db", "web", "stack-db-1", "stack-web-1", "stack-web-2",
        ]

    def test_scaling_down_does_not_change_the_service_name(self):
        """The regression this rule exists for: with one replica left, 'web' is
        still 'web', so a member list recorded at scale=3 still matches."""
        ps = _ps_json_result([
            _ps_row("aaa111", "stack-web-1", {
                COMPOSE_PROJECT_LABEL: "stack", COMPOSE_SERVICE_LABEL: "web",
            }),
        ])
        inspect = _inspect_result([
            ("aaa111", "/stack-web-1", "/app",
             '{"com.docker.compose.service":"web"}'),
        ])
        with patch("lmer_cli.service.subprocess.run", side_effect=[ps, inspect]):
            members = resolve_group("podman", "stack", announce=False)

        assert [m.service for m in members] == ["web"]
        assert member_of(members, "web").container_id == "aaa111"
        assert "web" in member_names(members)


class TestPartialInspect(_CliFallbackMixin):
    """A group is a live stack: containers come and go mid-read."""

    def test_a_vanished_container_does_not_fail_the_group(self):
        """`inspect a-gone b-present` prints the present row, complains on
        stderr and exits 1. The surviving members are the answer — the stack is
        up, and reporting it down flips a fleet row and refuses a spawn."""
        ps = _ps_json_result([
            _ps_row("aaa111", "stack-web-1", {COMPOSE_PROJECT_LABEL: "stack"}),
            _ps_row("bbb222", "stack-db-1", {COMPOSE_PROJECT_LABEL: "stack"}),
        ])
        partial = _inspect_result([
            ("aaa111", "/stack-web-1", "/app",
             '{"com.docker.compose.service":"web"}'),
        ])
        partial.returncode = 1
        partial.stderr = "Error: No such object: bbb222"
        with patch("lmer_cli.service.subprocess.run", side_effect=[ps, partial]):
            members = resolve_group("podman", "stack", announce=False)

        assert [m.service for m in members] == ["web"]

    def test_a_row_with_no_id_is_dropped(self):
        """What a runtime renders for a field it does not know; such a row names
        no container to exec into, so it cannot be a member."""
        ps = _ps_json_result([
            _ps_row("aaa111", "stack-web-1", {COMPOSE_PROJECT_LABEL: "stack"}),
            _ps_row("bbb222", "stack-db-1", {COMPOSE_PROJECT_LABEL: "stack"}),
        ])
        mixed = _inspect_result([
            ("<no value>", "/stack-web-1", "/app",
             '{"com.docker.compose.service":"web"}'),
            ("bbb222", "/stack-db-1", "/", '{"com.docker.compose.service":"db"}'),
        ])
        with patch("lmer_cli.service.subprocess.run", side_effect=[ps, mixed]):
            members = resolve_group("podman", "stack", announce=False)

        assert [m.service for m in members] == ["db"]


class TestIdFieldFallback(_CliFallbackMixin):
    """Neither id spelling can take the feature down across Podman versions."""

    def test_the_second_spelling_is_tried_when_the_first_yields_nothing(self):
        """Fallback: a runtime or template resolver that prefers ``{{.Id}}``
        gets the second spelling rather than a group that never resolves."""
        ps = _ps_json_result([
            _ps_row("aaa111", "stack-web-1", {COMPOSE_PROJECT_LABEL: "stack"}),
        ])
        unknown_field = _ps_result(
            "", returncode=125, stderr='template: unknown field ".ID"'
        )
        good = _inspect_result([
            ("aaa111", "/stack-web-1", "/app",
             '{"com.docker.compose.service":"web"}'),
        ])
        with patch(
            "lmer_cli.service.subprocess.run",
            side_effect=[ps, unknown_field, good],
        ) as m:
            members = resolve_group("podman", "stack", announce=False)

        assert [member.service for member in members] == ["web"]
        assert m.call_args_list[2].args[0][-1].startswith("{{.Id}}")

    def test_the_first_spelling_costs_one_call_when_it_works(self):
        ps = _ps_json_result([
            _ps_row("aaa111", "stack-web-1", {COMPOSE_PROJECT_LABEL: "stack"}),
        ])
        good = _inspect_result([
            ("aaa111", "/stack-web-1", "/app",
             '{"com.docker.compose.service":"web"}'),
        ])
        with patch(
            "lmer_cli.service.subprocess.run", side_effect=[ps, good]
        ) as m:
            resolve_group("podman", "stack", announce=False)

        assert len(m.call_args_list) == 2


class TestPodmanSocketSnapshot:
    """HTTP snapshot via Podman's active Unix socket with transparent CLI fallback."""

    @pytest.fixture(autouse=True)
    def _reset_socket_cache(self):
        from lmer_cli.service import _clear_socket_cache

        _clear_socket_cache()
        yield
        _clear_socket_cache()

    @staticmethod
    def _serve_unix_socket(sock_path, status: int, body_bytes: bytes):
        requests = []

        class _Handler(http.server.BaseHTTPRequestHandler):
            def do_GET(self):
                requests.append(self.path)
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body_bytes)))
                self.end_headers()
                self.wfile.write(body_bytes)

            def log_message(self, format, *args):
                pass

        server = socketserver.UnixStreamServer(str(sock_path), _Handler)
        server.server_name = "localhost"
        server.server_port = 0
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        return server, thread, requests

    @staticmethod
    def _info_result(
        *, service_is_remote: bool = False, socket_path: str = "", exists: bool = True
    ) -> MagicMock:
        return _ps_result(json.dumps({
            "host": {
                "serviceIsRemote": service_is_remote,
                "remoteSocket": {"path": socket_path, "exists": exists},
            }
        }))

    def test_explicit_container_host_unix_socket_skips_subprocesses(
        self, tmp_path, monkeypatch
    ):
        sock_path = tmp_path / "podman.sock"
        payload = [
            _ps_row("aaa111", "stack-web-1", {
                COMPOSE_PROJECT_LABEL: "stack", COMPOSE_SERVICE_LABEL: "web",
            }),
            _ps_row("bbb222", "standalone"),
        ]
        server, thread, requests = self._serve_unix_socket(
            sock_path, 200, json.dumps(payload).encode("utf-8")
        )
        try:
            monkeypatch.delenv("CONTAINER_CONNECTION", raising=False)
            monkeypatch.setenv("CONTAINER_HOST", f"unix://{sock_path}")
            with patch("lmer_cli.service.subprocess.run") as sub:
                containers = list_running_containers("podman")
                cid = resolve_container("podman", "standalone", announce=False)
                members = resolve_group(
                    "podman", "stack", announce=False, include_workdir=False
                )
            sub.assert_not_called()
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        assert len(containers) == 2
        assert containers[0] == RunningContainer(
            "aaa111",
            "stack-web-1",
            {COMPOSE_PROJECT_LABEL: "stack", COMPOSE_SERVICE_LABEL: "web"},
        )
        assert cid == "bbb222"
        assert [m.service for m in members] == ["web"]
        assert members[0].workdir is None
        assert all(p == "/v4.0.0/libpod/containers/json" for p in requests)

    def test_podman_info_socket_is_cached_across_queries(self, tmp_path, monkeypatch):
        sock_path = tmp_path / "podman.sock"
        payload = [_ps_row("aaa111", "web")]
        server, thread, requests = self._serve_unix_socket(
            sock_path, 200, json.dumps(payload).encode("utf-8")
        )
        info = self._info_result(service_is_remote=False, socket_path=str(sock_path))
        try:
            monkeypatch.delenv("CONTAINER_CONNECTION", raising=False)
            monkeypatch.delenv("CONTAINER_HOST", raising=False)
            with patch("lmer_cli.service.subprocess.run", side_effect=[info]) as sub:
                first = list_running_containers("podman")
                second = list_running_containers("podman")
            assert len(sub.call_args_list) == 1
            assert sub.call_args_list[0].args[0] == ["podman", "info", "--format", "json"]
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        assert first == [RunningContainer("aaa111", "web", {})]
        assert second == first
        assert len(requests) == 2

    @pytest.mark.parametrize(
        "status, body",
        [
            (500, b"internal error"),
            (200, b"not-valid-json"),
        ],
    )
    def test_socket_errors_fall_back_to_cli_ps_json(
        self, tmp_path, monkeypatch, caplog, status, body
    ):
        sock_path = tmp_path / "podman.sock"
        server, thread, _ = self._serve_unix_socket(sock_path, status, body)
        ps = _ps_json_result([_ps_row("fallback1", "web")])
        try:
            monkeypatch.delenv("CONTAINER_CONNECTION", raising=False)
            monkeypatch.setenv("CONTAINER_HOST", f"unix://{sock_path}")
            with caplog.at_level("DEBUG", logger="lmer_cli.service"):
                with patch("lmer_cli.service.subprocess.run", side_effect=[ps]) as sub:
                    containers = list_running_containers("podman")
        finally:
            server.shutdown()
            server.server_close()
            thread.join(timeout=5)

        assert len(sub.call_args_list) == 1
        assert containers == [RunningContainer("fallback1", "web", {})]
        assert "podman_socket_snapshot_failed" in caplog.text

    def test_unresponsive_socket_file_evicts_cache_and_falls_back(
        self, tmp_path, monkeypatch, caplog
    ):
        dead_sock = tmp_path / "stale.sock"
        info = self._info_result(service_is_remote=False, socket_path=str(dead_sock))
        ps = _ps_json_result([_ps_row("fallback2", "db")])
        monkeypatch.delenv("CONTAINER_CONNECTION", raising=False)
        monkeypatch.delenv("CONTAINER_HOST", raising=False)
        with caplog.at_level("DEBUG", logger="lmer_cli.service"):
            with patch("lmer_cli.service._is_unix_socket", return_value=True):
                with patch(
                    "lmer_cli.service.subprocess.run", side_effect=[info, ps]
                ) as sub:
                    containers = list_running_containers("podman")

        assert len(sub.call_args_list) == 2
        assert containers == [RunningContainer("fallback2", "db", {})]
        assert "podman_socket_snapshot_failed" in caplog.text

    def test_socket_path_policy(self, tmp_path, monkeypatch):
        sock_path = tmp_path / "podman.sock"
        monkeypatch.delenv("CONTAINER_CONNECTION", raising=False)
        monkeypatch.setenv("CONTAINER_HOST", f"unix://{sock_path}")
        monkeypatch.setattr("lmer_cli.service._is_unix_socket", lambda p: p == str(sock_path))

        assert _podman_socket_path("custom-runtime") is None
        assert _podman_socket_path("podman") == str(sock_path)

        monkeypatch.setenv("CONTAINER_HOST", "ssh://user@host/run/podman.sock")
        assert _podman_socket_path("podman") is None

        # Remote default connection or CONTAINER_CONNECTION -> never bypass CLI
        monkeypatch.setenv("CONTAINER_HOST", f"unix://{sock_path}")
        monkeypatch.setenv("CONTAINER_CONNECTION", "remote-conn")
        remote_info = self._info_result(
            service_is_remote=True, socket_path="/run/user/1000/podman/podman.sock"
        )
        with patch("lmer_cli.service.subprocess.run", return_value=remote_info) as sub:
            assert _podman_socket_path("podman") is None
            assert _podman_socket_path("podman") is None
        assert len(sub.call_args_list) == 1

        # Local connection with non-existent remoteSocket returns None and caches.
        monkeypatch.delenv("CONTAINER_CONNECTION", raising=False)
        monkeypatch.delenv("CONTAINER_HOST", raising=False)
        missing_info = self._info_result(
            service_is_remote=False, socket_path=str(sock_path), exists=False
        )
        with patch("lmer_cli.service.subprocess.run", return_value=missing_info) as sub:
            assert _podman_socket_path("podman") is None
            assert _podman_socket_path("podman") is None
        assert len(sub.call_args_list) == 1
