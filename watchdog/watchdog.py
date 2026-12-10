#!/usr/bin/env python3
from __future__ import annotations

import argparse
from contextlib import nullcontext
import fcntl
from functools import partial
import json
import sys
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Callable

from .auto_recovery import (
    AutoRecoveryError,
    AutoRecoveryManager,
    RecoveryPolicy,
    load_recovery_policies,
)
from .events import emit
from .github import GitHubClient, GitHubError
from .incident_manager import IncidentManager
from .incidents import IncidentStore, IncidentStoreError
from .persist import state_root, write_json_atomic
from .policy import (
    REPOSITORY_PATTERN,
    WORKFLOW_PATTERN,
    attempt_reason,
    bounded_int,
    failure_reason,
    first_attempt_reason,
    window_reason,
)
from .redaction import markdown_text, redact_text


class WatchdogError(RuntimeError):
    """Raised when configuration, state, or GitHub access is unsafe."""


@dataclass(frozen=True)
class WorkflowTarget:
    repository: str
    workflow: str
    name: str
    requires_business_receipt: bool = False


@dataclass(frozen=True)
class Config:
    alert_repository: str
    grace_minutes: int
    lookback_hours: int
    api_attempts: int
    alert_after_failures: int
    workflows: tuple[WorkflowTarget, ...]
    diagnostics_enabled: bool = True
    business_receipt_step: str = "Confirm business outcome"


@dataclass(frozen=True)
class Decision:
    eligible: bool
    reason: str


_positive_int = partial(bounded_int, minimum=1, error=WatchdogError)


def load_config(path: Path) -> Config:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WatchdogError(f"cannot load config {path}: {exc}") from exc

    if not isinstance(raw, dict):
        raise WatchdogError("config root must be an object")

    alert_repository = raw.get("alert_repository")
    if not isinstance(alert_repository, str) or not REPOSITORY_PATTERN.fullmatch(
        alert_repository
    ):
        raise WatchdogError("alert_repository must be an owner/repository name")

    grace_minutes = _positive_int(raw.get("grace_minutes", 15), "grace_minutes", maximum=180)
    lookback_hours = _positive_int(raw.get("lookback_hours", 24), "lookback_hours", maximum=168)
    api_attempts = _positive_int(raw.get("api_attempts", 3), "api_attempts", maximum=5)
    alert_after_failures = _positive_int(
        raw.get("alert_after_failures", 3),
        "alert_after_failures",
        maximum=12,
    )
    diagnostics_enabled = raw.get("diagnostics_enabled", True)
    if not isinstance(diagnostics_enabled, bool):
        raise WatchdogError("diagnostics_enabled must be a boolean")
    business_receipt_step = raw.get("business_receipt_step", "Confirm business outcome")
    if not isinstance(business_receipt_step, str) or not business_receipt_step.strip():
        raise WatchdogError("business_receipt_step must be a non-empty string")

    target_rows = raw.get("workflows")
    if not isinstance(target_rows, list) or not target_rows:
        raise WatchdogError("workflows must be a non-empty array")

    targets: list[WorkflowTarget] = []
    seen: set[tuple[str, str]] = set()
    for index, row in enumerate(target_rows):
        if not isinstance(row, dict):
            raise WatchdogError(f"workflows[{index}] must be an object")
        repository = row.get("repository")
        workflow = row.get("workflow")
        name = row.get("name")
        requires_business_receipt = row.get("requires_business_receipt", False)
        if not isinstance(repository, str) or not REPOSITORY_PATTERN.fullmatch(repository):
            raise WatchdogError(f"workflows[{index}].repository is invalid")
        if not isinstance(workflow, str) or not WORKFLOW_PATTERN.fullmatch(workflow):
            raise WatchdogError(f"workflows[{index}].workflow must be a YAML filename")
        if not isinstance(name, str) or not name.strip():
            raise WatchdogError(f"workflows[{index}].name must be non-empty")
        if not isinstance(requires_business_receipt, bool):
            raise WatchdogError(f"workflows[{index}].requires_business_receipt must be a boolean")
        key = (repository, workflow)
        if key in seen:
            raise WatchdogError(f"duplicate workflow target: {repository}/{workflow}")
        seen.add(key)
        targets.append(WorkflowTarget(repository, workflow, name.strip(), requires_business_receipt))

    return Config(
        alert_repository=alert_repository,
        grace_minutes=grace_minutes,
        lookback_hours=lookback_hours,
        api_attempts=api_attempts,
        alert_after_failures=alert_after_failures,
        workflows=tuple(targets),
        diagnostics_enabled=diagnostics_enabled,
        business_receipt_step=business_receipt_step.strip(),
    )


class StateStore:
    def __init__(self, path: Path) -> None:
        self.path = path

    def load(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"version": 1, "handled_runs": {}, "failures": {}}
        try:
            state = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise WatchdogError(f"cannot load state {self.path}: {exc}") from exc
        if not isinstance(state, dict) or state.get("version") != 1:
            raise WatchdogError(f"unsupported state format in {self.path}")
        if not isinstance(state.get("handled_runs"), dict) or not isinstance(
            state.get("failures"), dict
        ):
            raise WatchdogError(f"invalid state structure in {self.path}")
        return state

    def save(self, state: dict[str, Any]) -> None:
        write_json_atomic(self.path, state)


def parse_github_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise WatchdogError("run created_at is missing")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise WatchdogError(f"invalid GitHub timestamp: {value}") from exc
    if parsed.tzinfo is None:
        raise WatchdogError(f"GitHub timestamp has no timezone: {value}")
    return parsed.astimezone(UTC)


def _window_decision(
    run: dict[str, Any],
    *,
    now: datetime,
    grace: timedelta,
    lookback: timedelta,
    eligible_reason: str,
) -> Decision:
    created_at = parse_github_time(run.get("created_at"))
    reason = window_reason(now - created_at, grace=grace, lookback=lookback)
    if reason:
        return Decision(False, reason)
    return Decision(True, eligible_reason)


def evaluate_run(
    run: dict[str, Any],
    *,
    now: datetime,
    grace: timedelta,
    lookback: timedelta,
) -> Decision:
    """Rerun authority: a second attempt has already consumed the one rerun."""

    reason = failure_reason(run) or first_attempt_reason(run)
    if reason:
        return Decision(False, reason)
    return _window_decision(
        run, now=now, grace=grace, lookback=lookback, eligible_reason="needs_job_proof"
    )


def evaluate_diagnostic_run(
    run: dict[str, Any],
    *,
    now: datetime,
    grace: timedelta,
    lookback: timedelta,
) -> Decision:
    """Allow diagnosis of started or retried failures without granting rerun authority."""

    reason = failure_reason(run) or attempt_reason(run)
    if reason:
        return Decision(False, reason)
    return _window_decision(
        run, now=now, grace=grace, lookback=lookback, eligible_reason="diagnosis_candidate"
    )


def evaluate_jobs(payload: dict[str, Any]) -> Decision:
    jobs = payload.get("jobs")
    total_count = payload.get("total_count")
    if not isinstance(jobs, list) or not isinstance(total_count, int) or isinstance(total_count, bool):
        return Decision(False, "invalid_jobs_payload")
    if total_count != len(jobs):
        return Decision(False, "incomplete_jobs_payload")
    step_count = 0
    for job in jobs:
        if not isinstance(job, dict):
            return Decision(False, "invalid_job")
        steps = job.get("steps")
        if not isinstance(steps, list):
            return Decision(False, "invalid_steps_payload")
        step_count += len(steps)
    if step_count != 0:
        return Decision(False, "workflow_steps_present")
    return Decision(True, "zero_steps_confirmed")


class Watchdog:
    def __init__(
        self,
        *,
        config: Config,
        client: GitHubClient,
        state_store: StateStore,
        incident_store: IncidentStore | None = None,
        recovery_policies: tuple[RecoveryPolicy, ...] = (),
        dry_run: bool = False,
        now: Callable[[], datetime] | None = None,
    ) -> None:
        self.config = config
        self.client = client
        self.state_store = state_store
        self.dry_run = dry_run
        self.now = now or (lambda: datetime.now(UTC))
        self.state = state_store.load()
        self.incident_manager = (
            IncidentManager(
                store=incident_store,
                client=client,
                alert_repository=config.alert_repository,
                dry_run=dry_run,
                emit=emit,
                now=self.now,
                business_receipt_step=config.business_receipt_step,
            )
            if config.diagnostics_enabled and incident_store is not None
            else None
        )
        self.auto_recovery_manager = (
            AutoRecoveryManager(
                policies=recovery_policies,
                store=incident_store,
                client=client,
                alert_repository=config.alert_repository,
                dry_run=dry_run,
                emit=emit,
                now=self.now,
            )
            if recovery_policies and incident_store is not None
            else None
        )

    def _save(self) -> None:
        if not self.dry_run:
            self.state_store.save(self.state)

    def _alert_marker(self, target: WorkflowTarget, run_id: int) -> str:
        # The run id deliberately stays out of the marker: an outage usually
        # spans several runs, and a per-run marker can never match the issue the
        # previous run opened, so every attempt opened another one.
        del run_id
        key = f"{target.repository}:{target.workflow}"
        return f"<!-- agentops-watchdog:v1:{key} -->"

    def _record_failure(
        self,
        target: WorkflowTarget,
        run: dict[str, Any],
        jobs: dict[str, Any],
        error: Exception,
    ) -> None:
        run_id = run.get("id")
        if not isinstance(run_id, int):
            raise WatchdogError("failed run has no numeric id")
        key = str(run_id)
        failures = self.state["failures"]
        entry = failures.setdefault(key, {})
        entry.update(
            {
                "repository": target.repository,
                "workflow": target.workflow,
                "count": int(entry.get("count", 0)) + 1,
                "last_error": redact_text(error, maximum=1200),
                "updated_at": self.now().isoformat(),
            }
        )
        self._save()
        if int(entry["count"]) < self.config.alert_after_failures:
            return
        issue_number = entry.get("issue_number")
        if not isinstance(issue_number, int):
            marker = self._alert_marker(target, run_id)
            run_url = markdown_text(run.get("html_url") or run_id, maximum=500)
            body = (
                f"外部巡检已连续 {entry['count']} 次无法为零步骤定时失败请求安全重跑。\n\n"
                f"- Repository: `{target.repository}`\n"
                f"- Workflow: `{target.workflow}` ({markdown_text(target.name, maximum=200)})\n"
                f"- Run: {run_url}\n"
                f"- Last error: `{markdown_text(error, maximum=800)}`\n\n"
                "安全重跑边界保持不变；automated diagnostics 将只读分析现有元数据并补充诊断。"
            )
            issue_number, _ = self.client.ensure_alert_issue(
                repository=self.config.alert_repository,
                marker=marker,
                title=f"[Actions Reliability] recovery failed: {target.repository}/{target.workflow}",
                body=body,
            )
            entry["issue_number"] = issue_number
            self._save()
            emit(
                "alert_issue_opened",
                repository=target.repository,
                workflow=target.workflow,
                run_id=run_id,
                issue_number=issue_number,
            )
        if self.incident_manager is not None:
            self.incident_manager.record(
                target,
                run,
                jobs,
                kind="rerun_request_failed",
                error=error,
                issue_number=issue_number,
            )

    def _record_success(self, target: WorkflowTarget, run: dict[str, Any]) -> None:
        run_id = int(run["id"])
        key = str(run_id)
        failure = self.state["failures"].pop(key, None)
        handled = {
            "repository": target.repository,
            "workflow": target.workflow,
            "rerun_requested_at": self.now().isoformat(),
        }
        if isinstance(failure, dict) and isinstance(failure.get("issue_number"), int):
            handled["alert_close_pending"] = failure["issue_number"]
        self.state["handled_runs"][key] = handled
        self._save()
        self._reconcile_alert_for_run(key, handled)

    def _reconcile_alert_for_run(self, key: str, handled: dict[str, Any]) -> None:
        issue_number = handled.get("alert_close_pending")
        if not isinstance(issue_number, int) or self.dry_run:
            return
        try:
            self.client.close_alert_issue(
                self.config.alert_repository,
                issue_number,
                "外部巡检随后成功请求了安全重跑，自动关闭此运维告警。",
            )
        except GitHubError as exc:
            emit("alert_close_failed", run_id=int(key), error=redact_text(exc, maximum=1200))
            return
        handled.pop("alert_close_pending", None)
        self._save()
        emit("alert_issue_closed", run_id=int(key), issue_number=issue_number)

    def _reconcile_alerts(self) -> None:
        for key, handled in list(self.state["handled_runs"].items()):
            if isinstance(handled, dict):
                self._reconcile_alert_for_run(key, handled)
        self._prune_state()

    def _prune_state(self) -> None:
        """Drop old bookkeeping so state.json does not grow without bound."""
        retention = timedelta(hours=max(self.config.lookback_hours * 2, 168))
        cutoff = self.now() - retention
        changed = False

        def old(value: object) -> bool:
            if not isinstance(value, str):
                return False
            try:
                return parse_github_time(value) < cutoff
            except WatchdogError:
                return False

        for key, handled in list(self.state["handled_runs"].items()):
            if not isinstance(handled, dict) or "alert_close_pending" in handled:
                continue
            if old(handled.get("rerun_requested_at")):
                self.state["handled_runs"].pop(key, None)
                changed = True
        for key, failure in list(self.state["failures"].items()):
            if not isinstance(failure, dict) or "issue_number" in failure:
                continue
            if old(failure.get("updated_at")):
                self.state["failures"].pop(key, None)
                changed = True
        if changed:
            self._save()

    def scan_target(self, target: WorkflowTarget) -> bool:
        runs = self.client.list_workflow_runs(target)
        if not runs:
            emit("target_skipped", repository=target.repository, workflow=target.workflow, reason="no_runs")
            return True

        listed_run = runs[0]
        run_id_value = listed_run.get("id")
        if not isinstance(run_id_value, int):
            raise GitHubError(f"latest run has no numeric id for {target.repository}/{target.workflow}")
        if self.incident_manager is not None:
            self.incident_manager.reconcile(target, listed_run)
        if self.auto_recovery_manager is not None:
            self.auto_recovery_manager.reconcile(target)
        run = self.client.get_run(target.repository, run_id_value)
        diagnostic_decision = evaluate_diagnostic_run(
            run,
            now=self.now(),
            grace=timedelta(minutes=self.config.grace_minutes),
            lookback=timedelta(hours=self.config.lookback_hours),
        )
        decision = evaluate_run(
            run,
            now=self.now(),
            grace=timedelta(minutes=self.config.grace_minutes),
            lookback=timedelta(hours=self.config.lookback_hours),
        )
        if not decision.eligible:
            if diagnostic_decision.eligible:
                jobs = self.client.get_jobs(target.repository, run_id_value)
                kind = (
                    "failed_after_rerun"
                    if isinstance(run.get("run_attempt"), int) and int(run["run_attempt"]) > 1
                    else "workflow_execution_failed"
                )
                if self.incident_manager is not None:
                    self.incident_manager.record(target, run, jobs, kind=kind)
                if self.auto_recovery_manager is not None:
                    self.auto_recovery_manager.consider(target, run, jobs)
            emit(
                "target_skipped",
                repository=target.repository,
                workflow=target.workflow,
                run_id=run_id_value,
                reason=decision.reason,
            )
            return True

        jobs = self.client.get_jobs(target.repository, run_id_value)
        jobs_decision = evaluate_jobs(jobs)
        if not jobs_decision.eligible:
            if jobs_decision.reason == "workflow_steps_present":
                if self.incident_manager is not None:
                    self.incident_manager.record(
                        target,
                        run,
                        jobs,
                        kind="workflow_execution_failed",
                    )
                if self.auto_recovery_manager is not None:
                    self.auto_recovery_manager.consider(target, run, jobs)
            emit(
                "target_skipped",
                repository=target.repository,
                workflow=target.workflow,
                run_id=run_id_value,
                reason=jobs_decision.reason,
            )
            return True

        key = str(run_id_value)
        if key in self.state["handled_runs"]:
            emit(
                "target_skipped",
                repository=target.repository,
                workflow=target.workflow,
                run_id=run_id_value,
                reason="already_handled",
            )
            return True

        newest_runs = self.client.list_workflow_runs(target)
        newest_id = newest_runs[0].get("id") if newest_runs else None
        if newest_id != run_id_value:
            emit(
                "target_skipped",
                repository=target.repository,
                workflow=target.workflow,
                run_id=run_id_value,
                reason="newer_run_exists",
            )
            return True

        if self.dry_run:
            emit(
                "rerun_would_request",
                repository=target.repository,
                workflow=target.workflow,
                run_id=run_id_value,
            )
            return True

        try:
            self.client.rerun(target.repository, run_id_value)
        except GitHubError as exc:
            emit(
                "rerun_request_failed",
                repository=target.repository,
                workflow=target.workflow,
                run_id=run_id_value,
                error=redact_text(exc, maximum=1200),
            )
            self._record_failure(target, run, jobs, exc)
            return False

        self._record_success(target, run)
        emit(
            "rerun_requested",
            repository=target.repository,
            workflow=target.workflow,
            run_id=run_id_value,
        )
        return True

    def run(self) -> int:
        self._reconcile_alerts()
        failures = 0
        for target in self.config.workflows:
            try:
                ok = self.scan_target(target)
            except (WatchdogError, GitHubError, AutoRecoveryError, IncidentStoreError) as exc:
                failures += 1
                emit(
                    "target_error",
                    repository=target.repository,
                    workflow=target.workflow,
                    error=redact_text(exc, maximum=1200),
                )
            else:
                failures += 0 if ok else 1
        emit(
            "scan_complete",
            targets=len(self.config.workflows),
            failures=failures,
            dry_run=self.dry_run,
        )
        return 0 if failures == 0 else 1


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(
        description="Safely recover zero-step scheduled GitHub Actions failures.",
    )
    parser.add_argument("--config", type=Path, default=root / "conf" / "workflows.json")
    parser.add_argument("--state", type=Path, default=state_root() / "state.json")
    parser.add_argument("--lock", type=Path, default=state_root() / "watchdog.lock")
    parser.add_argument("--incidents", type=Path, default=state_root() / "incidents")
    parser.add_argument(
        "--recovery-policies",
        type=Path,
        default=None,
        help="Optional recovery policy JSON; recovery stays disabled when omitted",
    )
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--gh-path", default="gh")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = _parse_args(argv)
    try:
        config = load_config(args.config)
        recovery_policies = load_recovery_policies(args.recovery_policies) if args.recovery_policies else ()
        if not args.dry_run:
            args.lock.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        with (nullcontext() if args.dry_run else args.lock.open("a+", encoding="utf-8")) as lock_handle:
            if lock_handle is not None:
                try:
                    fcntl.flock(lock_handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    emit("scan_skipped", reason="another_instance_is_running")
                    return 0
            client = GitHubClient(gh_path=args.gh_path, api_attempts=config.api_attempts)
            watchdog = Watchdog(
                config=config,
                client=client,
                state_store=StateStore(args.state),
                incident_store=IncidentStore(args.incidents),
                recovery_policies=recovery_policies,
                dry_run=args.dry_run,
            )
            return watchdog.run()
    except (WatchdogError, GitHubError, AutoRecoveryError, IncidentStoreError) as exc:
        emit("fatal_error", error=redact_text(exc, maximum=1200))
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
