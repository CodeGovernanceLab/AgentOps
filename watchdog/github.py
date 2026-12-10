"""The `gh api` transport.

This code lived inside watchdog.py, which meant the read-only evidence collector
imported the whole rerun policy stack to make a GET, and then reached into the
private `_request` to do it. Transport does not depend on policy, so it sits
below it: the policy modules import this, this imports nothing of theirs.
"""

from __future__ import annotations

import json
import subprocess
import time
from typing import Any, Protocol
from urllib.parse import quote


class GitHubError(RuntimeError):
    """Raised when a GitHub CLI request fails."""


class TargetIdentity(Protocol):
    """The parts of a policy target a scheduled-run listing reads."""

    repository: str
    workflow: str


class GitHubClient:
    def __init__(
        self,
        *,
        gh_path: str = "/usr/bin/gh",
        api_attempts: int = 3,
        retry_delay_seconds: float = 2.0,
    ) -> None:
        self.gh_path = gh_path
        self.api_attempts = api_attempts
        self.retry_delay_seconds = retry_delay_seconds

    def _request(
        self,
        endpoint: str,
        *,
        method: str = "GET",
        payload: dict[str, object] | None = None,
    ) -> Any:
        command = [self.gh_path, "api", endpoint]
        if method != "GET":
            command.extend(["--method", method])
        request_body: str | None = None
        if payload is not None:
            command.extend(["--input", "-"])
            request_body = json.dumps(payload, ensure_ascii=False)

        # Only GET is retried: a repeated POST could dispatch twice.
        attempts = self.api_attempts if method == "GET" else 1
        last_error = "unknown GitHub CLI failure"
        for attempt in range(1, attempts + 1):
            try:
                completed = subprocess.run(
                    command,
                    input=request_body,
                    text=True,
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=False,
                    timeout=45,
                )
            except (OSError, subprocess.TimeoutExpired) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
            else:
                if completed.returncode == 0:
                    output = completed.stdout.strip()
                    if not output:
                        return {}
                    try:
                        return json.loads(output)
                    except json.JSONDecodeError as exc:
                        raise GitHubError(
                            f"GitHub returned invalid JSON for {endpoint}: {exc}"
                        ) from exc
                last_error = completed.stderr.strip()[-1200:] or (
                    f"gh exited with status {completed.returncode}"
                )
            if attempt < attempts:
                time.sleep(self.retry_delay_seconds * attempt)
        raise GitHubError(f"GitHub request failed for {endpoint}: {last_error}")

    def get(self, endpoint: str) -> Any:
        """Read one endpoint. No other method is exposed, so a read-only caller stays one."""

        return self._request(endpoint)

    def list_workflow_runs(self, target: TargetIdentity) -> list[dict[str, Any]]:
        return self.list_runs(target.repository, target.workflow, event="schedule", per_page=10)

    def list_runs(
        self,
        repository: str,
        workflow_name: str,
        *,
        event: str,
        per_page: int = 20,
    ) -> list[dict[str, Any]]:
        workflow = quote(workflow_name, safe="")
        encoded_event = quote(event, safe="")
        payload = self._request(
            f"repos/{repository}/actions/workflows/{workflow}/runs"
            f"?event={encoded_event}&per_page={per_page}"
        )
        runs = payload.get("workflow_runs") if isinstance(payload, dict) else None
        if not isinstance(runs, list):
            raise GitHubError(f"workflow run response is invalid for {repository}")
        return [run for run in runs if isinstance(run, dict)]

    def get_run(self, repository: str, run_id: int) -> dict[str, Any]:
        payload = self._request(f"repos/{repository}/actions/runs/{run_id}")
        if not isinstance(payload, dict):
            raise GitHubError(f"run response is invalid for {repository}/{run_id}")
        return payload

    def get_jobs(self, repository: str, run_id: int) -> dict[str, Any]:
        payload = self._request(
            f"repos/{repository}/actions/runs/{run_id}/jobs?filter=all&per_page=100"
        )
        if not isinstance(payload, dict) or not isinstance(payload.get("jobs"), list):
            raise GitHubError(f"jobs response is invalid for {repository}/{run_id}")
        return payload

    def has_business_receipt(self, repository: str, run_id: int, attempt: int, step_name: str = "Confirm business outcome") -> bool:
        payload = self.get(
            f"repos/{repository}/actions/runs/{run_id}/attempts/{attempt}/jobs?per_page=100"
        )
        jobs = payload.get("jobs") if isinstance(payload, dict) else None
        if not isinstance(jobs, list) or payload.get("total_count") != len(jobs):
            return False
        for job in jobs:
            if not isinstance(job, dict) or job.get("status") != "completed":
                continue
            steps = job.get("steps")
            if job.get("conclusion") != "success" or not isinstance(steps, list):
                continue
            if any(
                isinstance(step, dict)
                and step.get("name") == step_name
                and step.get("status") == "completed"
                and step.get("conclusion") == "success"
                for step in steps
            ):
                return True
        return False

    def rerun(self, repository: str, run_id: int) -> None:
        self._request(
            f"repos/{repository}/actions/runs/{run_id}/rerun",
            method="POST",
        )

    def dispatch_workflow(
        self,
        repository: str,
        workflow_name: str,
        *,
        ref: str,
        inputs: dict[str, str],
    ) -> None:
        workflow = quote(workflow_name, safe="")
        self._request(
            f"repos/{repository}/actions/workflows/{workflow}/dispatches",
            method="POST",
            payload={"ref": ref, "inputs": inputs},
        )

    def ensure_alert_issue(
        self,
        *,
        repository: str,
        marker: str,
        title: str,
        body: str,
    ) -> tuple[int, bool]:
        """Return the open issue carrying ``marker``, creating it when absent.

        The second element of the result is true only for a freshly created
        issue, so the caller can record a repeat failure on the existing issue
        instead of opening a second one.
        """

        page = 1
        while True:
            issues = self._request(f"repos/{repository}/issues?state=open&per_page=100&page={page}")
            if not isinstance(issues, list):
                raise GitHubError(f"issue response is invalid for {repository}")
            for issue in issues:
                if isinstance(issue, dict) and "pull_request" not in issue and marker in str(issue.get("body") or ""):
                    number = issue.get("number")
                    if isinstance(number, int):
                        return number, False
            if len(issues) < 100:
                break
            page += 1
        created = self._request(
            f"repos/{repository}/issues",
            method="POST",
            payload={"title": title, "body": f"{marker}\n\n{body}"},
        )
        number = created.get("number") if isinstance(created, dict) else None
        if not isinstance(number, int):
            raise GitHubError(f"created issue response is invalid for {repository}")
        return number, True

    def close_alert_issue(self, repository: str, issue_number: int, message: str) -> None:
        self._request(
            f"repos/{repository}/issues/{issue_number}/comments",
            method="POST",
            payload={"body": message},
        )
        self._request(
            f"repos/{repository}/issues/{issue_number}",
            method="PATCH",
            payload={"state": "closed"},
        )

    def comment_issue(self, repository: str, issue_number: int, message: str) -> None:
        self._request(
            f"repos/{repository}/issues/{issue_number}/comments",
            method="POST",
            payload={"body": message},
        )
