"""
GitLab Pipeline Monitor - Watch and debug CI/CD pipelines.

This module provides a GitLab API client for monitoring pipelines and jobs,
as well as helper functions for formatting output and watching pipeline status.
"""

import argparse
import json
import re
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Callable, Optional, Sequence

# The token lookup rule, not a second copy of it — see get_token. Stdlib-only
# module, so importing it costs nothing and cannot cycle back here.
from lmer_cli.tokens import (
    _env_or_host_fallback,
    _get_gitlab_token,
    _sanitize_hostname,
    enable_host_env_fallback,
)

# Pre-compiled regex for stripping ANSI escape codes
ANSI_PATTERN = re.compile(r"\x1b\[[0-9;]*[mK]|\[0K")

# Status icons for job display
STATUS_ICONS = {
    "success": "✅",
    "failed": "❌",
    "running": "🔄",
    "pending": "⏳",
    "skipped": "⏭️",
    "canceled": "🚫",
    "manual": "👆",
}

DEFAULT_POLL_INTERVAL = 10


class GitLabPipelineError(Exception):
    """Base exception for GitLab pipeline operations."""

    pass


class TokenNotFoundError(GitLabPipelineError):
    """Raised when no API token is found."""

    def __init__(self, env_var: str):
        self.env_var = env_var
        super().__init__(
            f"No token found. Set {env_var} — it always applies to this host; "
            "a generic GITLAB_TOKEN is used only for its issuing host "
            "(LMER_GITLAB_TOKEN_HOST, default the LMER_WORK_REPO host)"
        )


class ProjectNotFoundError(GitLabPipelineError):
    """Raised when a project cannot be found."""

    def __init__(self, project: str):
        self.project = project
        super().__init__(f"Could not find project {project}")


class PipelineNotFoundError(GitLabPipelineError):
    """Raised when a pipeline cannot be found."""

    def __init__(self, pipeline_id: int):
        self.pipeline_id = pipeline_id
        super().__init__(f"Could not fetch pipeline {pipeline_id}")


class MRPipelineNotFoundError(GitLabPipelineError):
    """Raised when no pipeline is found for a merge request."""

    def __init__(self, mr_id: int):
        self.mr_id = mr_id
        super().__init__(f"No pipeline found for MR {mr_id}")


class TraceNotFoundError(GitLabPipelineError):
    """Raised when a job trace cannot be fetched."""

    def __init__(self, job_id: int):
        self.job_id = job_id
        super().__init__(f"Could not fetch trace for job {job_id}")


class UnexpectedStatusError(GitLabPipelineError):
    """Raised when the pipeline status does not match --expect-status."""

    def __init__(self, status: Optional[str], expected: str):
        self.status = status
        self.expected = expected
        super().__init__(
            f"Pipeline status {status!r} does not match expected {expected!r}"
        )


class GitLabPipelineClient:
    """GitLab Pipeline API client."""

    def __init__(self, host: str, token: str):
        self.host = host
        self.token = token
        self.base_url = f"https://{host}/api/v4"

    def _request(
        self, endpoint: str, accept: str = "application/json"
    ) -> tuple[int, str]:
        """Make API request and return status code and response body."""
        url = f"{self.base_url}{endpoint}"
        req = urllib.request.Request(url)
        # Unredirected: urllib copies ordinary headers onto every redirect
        # hop, whatever host it points at (#593).
        req.add_unredirected_header("PRIVATE-TOKEN", self.token)
        req.add_header("Accept", accept)

        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")
        except urllib.error.URLError as e:
            return 0, str(e.reason)

    def request(
        self, endpoint: str, accept: str = "application/json"
    ) -> tuple[int, str]:
        """Status and body, for callers that must tell an error from an empty
        answer (`_get_json` folds every non-200 into None)."""
        return self._request(endpoint, accept=accept)

    def _get_json(self, endpoint: str) -> Optional[dict[str, Any]]:
        """Make API request and return parsed JSON."""
        status, body = self._request(endpoint)
        if status == 200:
            return json.loads(body)
        return None

    def get_project_id(self, project: str) -> Optional[int]:
        """Get project ID from path."""
        encoded = urllib.parse.quote(project, safe="")
        data = self._get_json(f"/projects/{encoded}")
        return data.get("id") if data else None

    def get_pipeline(self, project_id: int, pipeline_id: int) -> Optional[dict]:
        """Get pipeline details."""
        return self._get_json(f"/projects/{project_id}/pipelines/{pipeline_id}")

    def get_mr_pipeline(self, project_id: int, mr_id: int) -> Optional[dict]:
        """Get pipeline for a merge request."""
        mr = self._get_json(f"/projects/{project_id}/merge_requests/{mr_id}")
        if mr and "head_pipeline" in mr:
            return mr["head_pipeline"]
        return None

    def get_jobs(self, project_id: int, pipeline_id: int) -> list[dict]:
        """Get jobs for a pipeline."""
        data = self._get_json(f"/projects/{project_id}/pipelines/{pipeline_id}/jobs")
        return data if data else []

    def get_job_trace(self, project_id: int, job_id: int) -> Optional[str]:
        """Get job trace/log. Requires Accept: text/plain header."""
        status, body = self._request(
            f"/projects/{project_id}/jobs/{job_id}/trace", accept="text/plain"
        )
        if status == 200:
            return body
        return None

    def get_job(self, project_id: int, job_id: int) -> Optional[dict]:
        """Get job details."""
        return self._get_json(f"/projects/{project_id}/jobs/{job_id}")


def get_token(host: str) -> str:
    """Get API token for host.

    Delegates to the shared lookup (:func:`lmer_cli.tokens._get_gitlab_token`)
    rather than reading the environment here: the per-host
    ``GITLAB_TOKEN_{sanitized_host}`` entry is checked first, and the generic
    ``GITLAB_TOKEN`` applies only to the host that issued it
    (``LMER_GITLAB_TOKEN_HOST``, defaulting to the ``LMER_WORK_REPO`` host).
    A second copy of that scoping rule here is how one caller keeps sending a
    PAT to a third-party host after the other stopped (issue #161).

    Args:
        host: GitLab host (e.g., 'gitlab.example.com')

    Returns:
        API token string

    Raises:
        TokenNotFoundError: If no token is found in environment. A generic
            token refused for being issued elsewhere reads as "not found"
            here, and the shared lookup prints why, once per process.
    """
    token = _get_gitlab_token(host)
    if not token:
        raise TokenNotFoundError(f"GITLAB_TOKEN_{_sanitize_hostname(host)}")
    return token


def strip_ansi(text: str) -> str:
    """Strip ANSI escape codes from text."""
    return ANSI_PATTERN.sub("", text)


def format_job_status(job: dict) -> str:
    """Format job status with icon."""
    status = job.get("status", "unknown")
    icon = STATUS_ICONS.get(status, "❓")
    return f"{icon} {job['name']:20} {status:12} {job.get('stage', '')}"


def watch_pipeline(
    client: GitLabPipelineClient,
    project_id: int,
    pipeline_id: int,
    output: Callable[[str], None] = print,
    poll_interval: int = DEFAULT_POLL_INTERVAL,
) -> str:
    """Watch pipeline until complete, show failed job traces.

    Args:
        client: GitLab API client
        project_id: Project ID
        pipeline_id: Pipeline ID to watch
        output: Function to call with output lines (default: print)
        poll_interval: Seconds between status checks (default: 10)

    Returns:
        Final pipeline status

    Raises:
        PipelineNotFoundError: If pipeline cannot be fetched
    """
    output(f"Watching pipeline {pipeline_id}...")
    last_status = None

    while True:
        pipeline = client.get_pipeline(project_id, pipeline_id)
        if not pipeline:
            raise PipelineNotFoundError(pipeline_id)

        status = pipeline.get("status")
        if status != last_status:
            output(f"\nPipeline status: {status}")
            jobs = client.get_jobs(project_id, pipeline_id)
            for job in sorted(
                jobs, key=lambda j: (j.get("stage", ""), j.get("name", ""))
            ):
                output(f"  {format_job_status(job)}")
            last_status = status

        if status in ("success", "failed", "canceled", "skipped"):
            output(f"\nPipeline finished: {status}")

            # Show traces for failed jobs
            if status == "failed":
                jobs = client.get_jobs(project_id, pipeline_id)
                failed = [j for j in jobs if j.get("status") == "failed"]
                for job in failed:
                    output(f"\n{'='*60}")
                    output(f"FAILED JOB: {job['name']} (id: {job['id']})")
                    output(f"{'='*60}")
                    trace = client.get_job_trace(project_id, job["id"])
                    if trace:
                        # Show last 50 lines, strip ANSI
                        lines = strip_ansi(trace).strip().split("\n")
                        output("\n".join(lines[-50:]))
                    else:
                        output("(Could not fetch trace)")
            return status

        time.sleep(poll_interval)


def show_trace(
    client: GitLabPipelineClient,
    project_id: int,
    job_id: int,
    output: Callable[[str], None] = print,
) -> str:
    """Show trace for a specific job.

    Args:
        client: GitLab API client
        project_id: Project ID
        job_id: Job ID
        output: Function to call with output lines (default: print)

    Returns:
        The job trace content

    Raises:
        TraceNotFoundError: If trace cannot be fetched
    """
    job = client.get_job(project_id, job_id)
    if job:
        output(f"Job: {job['name']} ({job['status']})")
        output(f"Stage: {job.get('stage', 'N/A')}")
        if job.get("failure_reason"):
            output(f"Failure reason: {job['failure_reason']}")
        output("=" * 60)

    trace = client.get_job_trace(project_id, job_id)
    if trace:
        cleaned = strip_ansi(trace)
        output(cleaned)
        return cleaned
    else:
        raise TraceNotFoundError(job_id)


def show_status(
    client: GitLabPipelineClient,
    project_id: int,
    pipeline_id: int,
    output: Callable[[str], None] = print,
) -> dict:
    """Show current pipeline status.

    Args:
        client: GitLab API client
        project_id: Project ID
        pipeline_id: Pipeline ID
        output: Function to call with output lines (default: print)

    Returns:
        Pipeline data dict

    Raises:
        PipelineNotFoundError: If pipeline cannot be fetched
    """
    pipeline = client.get_pipeline(project_id, pipeline_id)
    if not pipeline:
        raise PipelineNotFoundError(pipeline_id)

    output(f"Pipeline {pipeline_id}: {pipeline.get('status')}")
    output(f"URL: {pipeline.get('web_url', 'N/A')}")

    jobs = client.get_jobs(project_id, pipeline_id)
    if jobs:
        output("\nJobs:")
        for job in sorted(
            jobs, key=lambda j: (j.get("stage", ""), j.get("name", ""))
        ):
            output(f"  {format_job_status(job)}")

    return pipeline


def check_expected_status(status: Optional[str], expected: Optional[str]) -> None:
    """Enforce the --expect-status contract on a resolved pipeline status.

    A no-op when no expectation was given or when the status matches;
    otherwise raises UnexpectedStatusError (a GitLabPipelineError, so the
    CLI exits non-zero). This is what makes
    `work verify ... -- gitlab-pipeline ... --expect-status success` a real
    receipt: a red or still-running pipeline can never exit 0.

    Args:
        status: Resolved pipeline status (plain status mode or the final
            status from watch mode)
        expected: Expected status (e.g. 'success'), or None to skip

    Raises:
        UnexpectedStatusError: If expected is set and status differs
    """
    if expected is not None and status != expected:
        raise UnexpectedStatusError(status, expected)


def resolve_pipeline_id(
    client: GitLabPipelineClient,
    project_id: int,
    id_value: int,
    is_mr: bool = False,
    output: Callable[[str], None] = print,
) -> int:
    """Resolve a pipeline ID, handling MR lookups if needed.

    Args:
        client: GitLab API client
        project_id: Project ID
        id_value: Pipeline ID or MR ID
        is_mr: If True, treat id_value as an MR ID
        output: Function to call with output lines (default: print)

    Returns:
        Pipeline ID

    Raises:
        MRPipelineNotFoundError: If no pipeline found for MR
    """
    if is_mr:
        pipeline = client.get_mr_pipeline(project_id, id_value)
        if not pipeline:
            raise MRPipelineNotFoundError(id_value)
        pipeline_id = pipeline["id"]
        output(f"MR {id_value} -> Pipeline {pipeline_id}")
        return pipeline_id
    return id_value


_CLI_EPILOG = """\
Examples:
  lmer gitlab pipeline group/project 229 --watch
  lmer gitlab pipeline group/project 9 --mr --watch
  lmer gitlab pipeline group/project 921 --trace
  lmer gitlab pipeline group/project 229 --expect-status success

Environment:
  GITLAB_HOST: GitLab instance hostname (e.g. gitlab.example.com)
  GITLAB_TOKEN_<sanitized_host>: Per-host API token
  GITLAB_TOKEN: Fallback API token scoped to LMER_GITLAB_TOKEN_HOST
"""


def main(argv: Optional[Sequence[str]] = None) -> int:
    """CLI entrypoint for ``lmer gitlab pipeline`` and ``gitlab-pipeline``."""
    parser = argparse.ArgumentParser(
        description="GitLab Pipeline Monitor",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        epilog=_CLI_EPILOG,
    )
    parser.add_argument("project", help="Project path (e.g., group/project)")
    parser.add_argument("id", type=int, help="Pipeline ID, MR ID, or Job ID")
    parser.add_argument("--mr", action="store_true", help="ID is a merge request ID")
    parser.add_argument("--watch", "-w", action="store_true", help="Watch until complete")
    parser.add_argument("--trace", "-t", action="store_true", help="Get job trace (ID is job ID)")
    parser.add_argument(
        "--host",
        default=None,
        help="GitLab host (default: $GITLAB_HOST)",
    )
    parser.add_argument(
        "--expect-status",
        metavar="STATUS",
        help="Exit non-zero unless the (final) pipeline status equals STATUS "
             "(e.g. success); applies to status and --watch modes",
    )

    args = parser.parse_args(None if argv is None else list(argv))
    # CLI boundary: scoped host ~/.lmer/.env forge keys (D5).
    enable_host_env_fallback()
    host = args.host or _env_or_host_fallback("GITLAB_HOST")
    if not host:
        parser.error("--host is required (or set GITLAB_HOST)")

    try:
        token = get_token(host)
        client = GitLabPipelineClient(host, token)

        project_id = client.get_project_id(args.project)
        if not project_id:
            raise ProjectNotFoundError(args.project)

        if args.trace:
            show_trace(client, project_id, args.id)
            return 0

        pipeline_id = resolve_pipeline_id(client, project_id, args.id, is_mr=args.mr)

        if args.watch:
            status = watch_pipeline(client, project_id, pipeline_id)
        else:
            pipeline = show_status(client, project_id, pipeline_id)
            status = pipeline.get("status")

        check_expected_status(status, args.expect_status)
        return 0
    except GitLabPipelineError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1
