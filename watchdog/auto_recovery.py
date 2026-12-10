from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, Callable, Protocol

from .incidents import STATUS_RECOVERED, IncidentStore, IncidentStoreError, make_incident_id
from .policy import (
    REPOSITORY_PATTERN,
    WORKFLOW_PATTERN,
    bounded_int,
    failure_reason,
    first_attempt_reason,
)
from .redaction import markdown_text


class AutoRecoveryError(RuntimeError):
    """Raised when a recovery policy or persisted transition is unsafe."""


@dataclass(frozen=True)
class StepProof:
    name: str
    conclusion: str


@dataclass(frozen=True)
class JobProof:
    name: str
    conclusion: str
    steps: tuple[StepProof, ...]


@dataclass(frozen=True)
class RecoveryPolicy:
    policy_id: str
    repository: str
    source_workflow: str
    maintenance_repository: str
    maintenance_workflow: str
    maintenance_ref: str
    run_name_prefix: str
    minimum_source_age_minutes: int
    maximum_source_age_minutes: int
    discovery_minutes: int
    timeout_minutes: int
    jobs: tuple[JobProof, ...]


@dataclass(frozen=True)
class RecoveryDecision:
    eligible: bool
    reason: str


class RecoveryTarget(Protocol):
    repository: str
    workflow: str


class RecoveryClient(Protocol):
    def list_workflow_runs(self, target: RecoveryTarget) -> list[dict[str, Any]]: ...

    def list_runs(
        self, repository: str, workflow: str, *, event: str, per_page: int = 20
    ) -> list[dict[str, Any]]: ...

    def get_run(self, repository: str, run_id: int) -> dict[str, Any]: ...

    def get_jobs(self, repository: str, run_id: int) -> dict[str, Any]: ...

    def dispatch_workflow(
        self,
        repository: str,
        workflow: str,
        *,
        ref: str,
        inputs: dict[str, str],
    ) -> None: ...

    def rerun(self, repository: str, run_id: int) -> None: ...

    def comment_issue(self, repository: str, issue_number: int, message: str) -> None: ...


Emit = Callable[..., None]


_bounded_int = partial(bounded_int, error=AutoRecoveryError)


def _required_string(row: dict[str, Any], key: str, context: str) -> str:
    value = row.get(key)
    if not isinstance(value, str) or not value.strip():
        raise AutoRecoveryError(f"{context}.{key} must be a non-empty string")
    return value.strip()


def load_recovery_policies(path: Path) -> tuple[RecoveryPolicy, ...]:
    try:
        raw = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise AutoRecoveryError(f"cannot load recovery policies {path}: {exc}") from exc
    if not isinstance(raw, dict) or raw.get("version") != 1:
        raise AutoRecoveryError("recovery policy root must have version 1")
    rows = raw.get("policies")
    if not isinstance(rows, list):
        raise AutoRecoveryError("recovery policies must be an array")

    policies: list[RecoveryPolicy] = []
    seen_ids: set[str] = set()
    seen_targets: set[tuple[str, str]] = set()
    for index, row in enumerate(rows):
        context = f"policies[{index}]"
        if not isinstance(row, dict):
            raise AutoRecoveryError(f"{context} must be an object")
        policy_id = _required_string(row, "id", context)
        repository = _required_string(row, "repository", context)
        source_workflow = _required_string(row, "source_workflow", context)
        if not REPOSITORY_PATTERN.fullmatch(repository):
            raise AutoRecoveryError(f"{context}.repository is invalid")
        if not WORKFLOW_PATTERN.fullmatch(source_workflow):
            raise AutoRecoveryError(f"{context}.source_workflow is invalid")
        if policy_id in seen_ids or (repository, source_workflow) in seen_targets:
            raise AutoRecoveryError(f"duplicate recovery policy: {policy_id}")
        seen_ids.add(policy_id)
        seen_targets.add((repository, source_workflow))

        job_rows = row.get("jobs")
        if not isinstance(job_rows, list) or not job_rows:
            raise AutoRecoveryError(f"{context}.jobs must be a non-empty array")
        jobs: list[JobProof] = []
        job_names: set[str] = set()
        for job_index, job_row in enumerate(job_rows):
            job_context = f"{context}.jobs[{job_index}]"
            if not isinstance(job_row, dict):
                raise AutoRecoveryError(f"{job_context} must be an object")
            job_name = _required_string(job_row, "name", job_context)
            if job_name in job_names:
                raise AutoRecoveryError(f"duplicate job proof: {job_name}")
            job_names.add(job_name)
            step_rows = job_row.get("steps")
            if not isinstance(step_rows, list) or not step_rows:
                raise AutoRecoveryError(f"{job_context}.steps must be a non-empty array")
            steps: list[StepProof] = []
            step_names: set[str] = set()
            for step_index, step_row in enumerate(step_rows):
                step_context = f"{job_context}.steps[{step_index}]"
                if not isinstance(step_row, dict):
                    raise AutoRecoveryError(f"{step_context} must be an object")
                step_name = _required_string(step_row, "name", step_context)
                if step_name in step_names:
                    raise AutoRecoveryError(f"duplicate step proof in {job_name}: {step_name}")
                step_names.add(step_name)
                steps.append(
                    StepProof(
                        name=step_name,
                        conclusion=_required_string(step_row, "conclusion", step_context),
                    )
                )
            jobs.append(
                JobProof(
                    name=job_name,
                    conclusion=_required_string(job_row, "conclusion", job_context),
                    steps=tuple(steps),
                )
            )

        discovery_minutes = _bounded_int(
            row.get("discovery_minutes", 15),
            f"{context}.discovery_minutes",
            minimum=5,
            maximum=60,
        )
        timeout_minutes = _bounded_int(
            row.get("timeout_minutes", 30),
            f"{context}.timeout_minutes",
            minimum=10,
            maximum=120,
        )
        if timeout_minutes <= discovery_minutes:
            raise AutoRecoveryError(f"{context}.timeout_minutes must exceed discovery_minutes")
        maintenance_workflow = _required_string(row, "maintenance_workflow", context)
        if not WORKFLOW_PATTERN.fullmatch(maintenance_workflow):
            raise AutoRecoveryError(f"{context}.maintenance_workflow is invalid")
        maintenance_repository = _required_string(
            row, "maintenance_repository", context
        )
        if not REPOSITORY_PATTERN.fullmatch(maintenance_repository):
            raise AutoRecoveryError(f"{context}.maintenance_repository is invalid")
        minimum_source_age_minutes = _bounded_int(
            row.get("minimum_source_age_minutes", 15),
            f"{context}.minimum_source_age_minutes",
            minimum=5,
            maximum=180,
        )
        maximum_source_age_minutes = _bounded_int(
            row.get("maximum_source_age_minutes", 1440),
            f"{context}.maximum_source_age_minutes",
            minimum=60,
            maximum=2880,
        )
        if maximum_source_age_minutes <= minimum_source_age_minutes:
            raise AutoRecoveryError(
                f"{context}.maximum_source_age_minutes must exceed minimum_source_age_minutes"
            )
        policies.append(
            RecoveryPolicy(
                policy_id=policy_id,
                repository=repository,
                source_workflow=source_workflow,
                maintenance_repository=maintenance_repository,
                maintenance_workflow=maintenance_workflow,
                maintenance_ref=_required_string(row, "maintenance_ref", context),
                run_name_prefix=_required_string(row, "run_name_prefix", context),
                minimum_source_age_minutes=minimum_source_age_minutes,
                maximum_source_age_minutes=maximum_source_age_minutes,
                discovery_minutes=discovery_minutes,
                timeout_minutes=timeout_minutes,
                jobs=tuple(jobs),
            )
        )
    return tuple(policies)


def evaluate_recovery_candidate(
    policy: RecoveryPolicy,
    run: dict[str, Any],
    jobs_payload: dict[str, Any],
) -> RecoveryDecision:
    reason = failure_reason(run) or first_attempt_reason(run)
    if reason:
        return RecoveryDecision(False, reason)

    jobs = jobs_payload.get("jobs")
    total_count = jobs_payload.get("total_count")
    if not isinstance(jobs, list) or not isinstance(total_count, int):
        return RecoveryDecision(False, "invalid_jobs_payload")
    if total_count != len(jobs):
        return RecoveryDecision(False, "incomplete_jobs_payload")
    if len(jobs) != len(policy.jobs):
        return RecoveryDecision(False, "unexpected_job_set")

    expected_jobs = {job.name: job for job in policy.jobs}
    actual_names = [job.get("name") for job in jobs if isinstance(job, dict)]
    if (
        len(actual_names) != len(jobs)
        or any(not isinstance(name, str) for name in actual_names)
        or set(actual_names) != set(expected_jobs)
    ):
        return RecoveryDecision(False, "unexpected_job_set")
    for job in jobs:
        assert isinstance(job, dict)
        expected_job = expected_jobs[str(job["name"])]
        if job.get("status") != "completed" or job.get("conclusion") != expected_job.conclusion:
            return RecoveryDecision(False, f"unexpected_job_result:{expected_job.name}")
        steps = job.get("steps")
        if not isinstance(steps, list) or len(steps) != len(expected_job.steps):
            return RecoveryDecision(False, f"unexpected_step_set:{expected_job.name}")
        expected_steps = {step.name: step for step in expected_job.steps}
        actual_step_names = [step.get("name") for step in steps if isinstance(step, dict)]
        if (
            len(actual_step_names) != len(steps)
            or any(not isinstance(name, str) for name in actual_step_names)
            or set(actual_step_names) != set(expected_steps)
        ):
            return RecoveryDecision(False, f"unexpected_step_set:{expected_job.name}")
        for step in steps:
            assert isinstance(step, dict)
            expected_step = expected_steps[str(step["name"])]
            if (
                step.get("status") != "completed"
                or step.get("conclusion") != expected_step.conclusion
            ):
                return RecoveryDecision(
                    False,
                    f"unexpected_step_result:{expected_job.name}/{expected_step.name}",
                )
    return RecoveryDecision(True, "exact_failure_proof")


def _parse_time(value: object) -> datetime:
    if not isinstance(value, str):
        raise AutoRecoveryError("timestamp is missing")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError as exc:
        raise AutoRecoveryError(f"invalid timestamp: {value}") from exc
    if parsed.tzinfo is None:
        raise AutoRecoveryError("timestamp has no timezone")
    return parsed.astimezone(UTC)


class AutoRecoveryManager:
    """Owns a fail-closed, repository-specific maintenance and rerun state machine."""

    TERMINAL_PHASES = frozenset({"rerun_requested", "escalated"})

    def __init__(
        self,
        *,
        policies: tuple[RecoveryPolicy, ...],
        store: IncidentStore,
        client: RecoveryClient,
        alert_repository: str,
        dry_run: bool,
        emit: Emit,
        now: Callable[[], datetime],
    ) -> None:
        self.policies = {
            (policy.repository, policy.source_workflow): policy for policy in policies
        }
        self.store = store
        self.client = client
        self.alert_repository = alert_repository
        self.dry_run = dry_run
        self.emit = emit
        self.now = now

    def _policy_for(self, target: RecoveryTarget) -> RecoveryPolicy | None:
        return self.policies.get((target.repository, target.workflow))

    def _automation(self, record: dict[str, Any]) -> dict[str, Any]:
        automation = record.get("automation")
        return dict(automation) if isinstance(automation, dict) else {}

    def _update(self, record: dict[str, Any], **changes: object) -> dict[str, Any]:
        if self.dry_run:
            return record
        automation = self._automation(record)
        automation.update(changes)
        updated, _ = self.store.update(str(record["incident_id"]), {"automation": automation})
        return updated

    def _comment(self, record: dict[str, Any], message: str) -> None:
        issue_number = record.get("issue_number")
        if not isinstance(issue_number, int) or self.dry_run:
            return
        try:
            self.client.comment_issue(self.alert_repository, issue_number, message)
        except RuntimeError as exc:
            self.emit(
                "auto_recovery_comment_failed",
                incident_id=record.get("incident_id"),
                error=markdown_text(exc, maximum=800),
            )

    def _escalate(self, record: dict[str, Any], reason: str) -> None:
        automation = self._automation(record)
        if automation.get("phase") == "escalated":
            return
        if not self.dry_run:
            record = self._update(
                record,
                phase="escalated",
                escalation_reason=reason,
                escalated_at=self.now().astimezone(UTC).isoformat(),
            )
            self._comment(
                record,
                "## 受控自动恢复已停止\n\n"
                f"原因：`{markdown_text(reason, maximum=400)}`。不会自动重复维护或重跑，"
                "请按现有诊断证据人工处理。",
            )
        self.emit(
            "auto_recovery_escalated",
            incident_id=record.get("incident_id"),
            reason=reason,
        )

    def consider(
        self,
        target: RecoveryTarget,
        run: dict[str, Any],
        jobs: dict[str, Any],
    ) -> None:
        policy = self._policy_for(target)
        if policy is None:
            return
        decision = evaluate_recovery_candidate(policy, run, jobs)
        run_id = run.get("id")
        run_attempt = run.get("run_attempt")
        if not isinstance(run_id, int) or not isinstance(run_attempt, int):
            self.emit("auto_recovery_skipped", reason="invalid_source_identity")
            return
        incident_id = make_incident_id(
            target.repository,
            target.workflow,
            run_id,
            run_attempt,
        )
        if not decision.eligible:
            self.emit(
                "auto_recovery_skipped",
                incident_id=incident_id,
                reason=decision.reason,
            )
            return
        try:
            source_age = self.now().astimezone(UTC) - _parse_time(run.get("created_at"))
        except AutoRecoveryError as exc:
            self.emit("auto_recovery_skipped", incident_id=incident_id, reason=str(exc))
            return
        if source_age < timedelta(minutes=policy.minimum_source_age_minutes):
            self.emit(
                "auto_recovery_skipped",
                incident_id=incident_id,
                reason="within_source_grace_period",
            )
            return
        if source_age > timedelta(minutes=policy.maximum_source_age_minutes):
            self.emit(
                "auto_recovery_skipped",
                incident_id=incident_id,
                reason="source_outside_lookback",
            )
            return
        if self.dry_run:
            self.emit("auto_recovery_would_dispatch", incident_id=incident_id)
            return
        try:
            record = self.store.get(incident_id)
        except IncidentStoreError as exc:
            self.emit("auto_recovery_skipped", incident_id=incident_id, reason=str(exc))
            return
        if not isinstance(record.get("issue_number"), int):
            self.emit(
                "auto_recovery_skipped",
                incident_id=incident_id,
                reason="audit_issue_missing",
            )
            return
        if record.get("status") == STATUS_RECOVERED or self._automation(record).get("phase"):
            return

        newest = self.client.list_workflow_runs(target)
        if not newest or newest[0].get("id") != run.get("id"):
            self.emit(
                "auto_recovery_skipped",
                incident_id=incident_id,
                reason="newer_schedule_exists",
            )
            return
        current = self.client.get_run(target.repository, run_id)
        current_jobs = self.client.get_jobs(target.repository, run_id)
        current_decision = evaluate_recovery_candidate(policy, current, current_jobs)
        if not current_decision.eligible:
            self.emit(
                "auto_recovery_skipped",
                incident_id=incident_id,
                reason=f"recheck_failed:{current_decision.reason}",
            )
            return

        requested_at = self.now().astimezone(UTC).isoformat()
        record = self._update(
            record,
            policy_id=policy.policy_id,
            phase="dispatching",
            dispatch_requested_at=requested_at,
        )
        try:
            self.client.dispatch_workflow(
                policy.maintenance_repository,
                policy.maintenance_workflow,
                ref=policy.maintenance_ref,
                inputs={"incident_id": incident_id},
            )
        except RuntimeError as exc:
            self._escalate(record, f"maintenance_dispatch_failed:{markdown_text(exc, maximum=400)}")
            return
        record = self._update(record, phase="maintenance_waiting", dispatched_at=requested_at)
        self._comment(
            record,
            "## 已启动受控自动恢复\n\n"
            f"已调度固定基础设施恢复 workflow，关联事件：`{incident_id}`。"
            "只有维护成功且原失败证据复核仍完全一致时，才会请求一次原 run 重跑。",
        )
        self.emit("auto_recovery_dispatched", incident_id=incident_id)

    def _matching_maintenance_run(
        self,
        policy: RecoveryPolicy,
        record: dict[str, Any],
        runs: list[dict[str, Any]],
    ) -> dict[str, Any] | None:
        incident_id = str(record["incident_id"])
        expected_title = f"{policy.run_name_prefix} {incident_id}"
        requested_at = _parse_time(self._automation(record).get("dispatch_requested_at"))
        matches: list[dict[str, Any]] = []
        for run in runs:
            if (
                run.get("event") != "workflow_dispatch"
                or run.get("display_title") != expected_title
            ):
                continue
            try:
                created_at = _parse_time(run.get("created_at"))
            except AutoRecoveryError:
                continue
            if created_at >= requested_at - timedelta(minutes=1):
                matches.append(run)
        if len(matches) > 1:
            raise AutoRecoveryError("multiple correlated maintenance runs")
        return matches[0] if matches else None

    def _request_rerun(
        self,
        target: RecoveryTarget,
        policy: RecoveryPolicy,
        record: dict[str, Any],
    ) -> None:
        if self.dry_run:
            self.emit("auto_recovery_would_rerun", incident_id=record.get("incident_id"))
            return
        source_run_id = record.get("run_id")
        if not isinstance(source_run_id, int):
            self._escalate(record, "source_run_id_invalid")
            return
        source_run = self.client.get_run(policy.repository, source_run_id)
        source_attempt = source_run.get("run_attempt")
        record_attempt = record.get("run_attempt")
        if not isinstance(record_attempt, int):
            self._escalate(record, "source_run_attempt_invalid")
            return
        if isinstance(source_attempt, int) and source_attempt > record_attempt:
            self._update(record, phase="rerun_requested", rerun_inferred_at=self.now().astimezone(UTC).isoformat())
            return
        try:
            source_age = self.now().astimezone(UTC) - _parse_time(
                source_run.get("created_at")
            )
        except AutoRecoveryError as exc:
            self._escalate(record, f"source_recheck_failed:{exc}")
            return
        if source_age < timedelta(minutes=policy.minimum_source_age_minutes):
            self._escalate(record, "source_recheck_failed:within_source_grace_period")
            return
        if source_age > timedelta(minutes=policy.maximum_source_age_minutes):
            self._escalate(record, "source_recheck_failed:source_outside_lookback")
            return
        source_jobs = self.client.get_jobs(policy.repository, source_run_id)
        decision = evaluate_recovery_candidate(policy, source_run, source_jobs)
        if not decision.eligible:
            self._escalate(record, f"source_recheck_failed:{decision.reason}")
            return
        newest = self.client.list_workflow_runs(target)
        if (
            not newest
            or newest[0].get("id") != source_run_id
            or newest[0].get("run_attempt") != 1
        ):
            self._escalate(record, "newer_schedule_exists")
            return

        record = self._update(
            record,
            phase="rerun_dispatching",
            rerun_requested_at=self.now().astimezone(UTC).isoformat(),
        )
        try:
            self.client.rerun(policy.repository, source_run_id)
        except RuntimeError as exc:
            self._escalate(record, f"rerun_request_failed:{markdown_text(exc, maximum=400)}")
            return
        record = self._update(record, phase="rerun_requested")
        self._comment(
            record,
            "## 固定基础设施恢复成功\n\n"
            "原失败 run 和完整 step 证据已再次通过白名单校验，可靠性控制器已请求唯一一次重跑。"
            "如果第二次仍失败，将只保留诊断并升级人工处理。",
        )
        self.emit(
            "auto_recovery_rerun_requested",
            incident_id=record.get("incident_id"),
            run_id=source_run_id,
        )

    def reconcile(self, target: RecoveryTarget) -> None:
        policy = self._policy_for(target)
        if policy is None:
            return
        if self.dry_run:
            self.emit("auto_recovery_reconcile_read_only", repository=target.repository)
            return
        try:
            records = [
                record
                for record in self.store.list_records()
                if record.get("repository") == policy.repository
                and record.get("workflow") == policy.source_workflow
                and record.get("status") != STATUS_RECOVERED
                and self._automation(record).get("policy_id") == policy.policy_id
                and self._automation(record).get("phase") not in self.TERMINAL_PHASES
            ]
        except IncidentStoreError as exc:
            self.emit(
                "auto_recovery_reconcile_failed",
                repository=target.repository,
                error=str(exc),
            )
            return
        if not records:
            return
        maintenance_runs: list[dict[str, Any]] | None = None
        for record in records:
            automation = self._automation(record)
            phase = automation.get("phase")
            if phase == "rerun_dispatching":
                source_run_id = record.get("run_id")
                if not isinstance(source_run_id, int):
                    self._escalate(record, "source_run_id_invalid")
                    continue
                source_run = self.client.get_run(policy.repository, source_run_id)
                source_attempt = source_run.get("run_attempt")
                record_attempt = record.get("run_attempt")
                if not isinstance(source_attempt, int) or not isinstance(record_attempt, int):
                    self._escalate(record, "source_run_attempt_invalid")
                    continue
                if source_attempt > record_attempt:
                    self._update(
                        record,
                        phase="rerun_requested",
                        rerun_inferred_at=self.now().astimezone(UTC).isoformat(),
                    )
                    continue
                requested_at = _parse_time(automation.get("rerun_requested_at"))
                if self.now().astimezone(UTC) - requested_at > timedelta(
                    minutes=policy.discovery_minutes
                ):
                    self._escalate(record, "rerun_request_result_ambiguous")
                continue
            if phase not in {"dispatching", "maintenance_waiting", "maintenance_running"}:
                self._escalate(record, "invalid_automation_phase")
                continue
            if maintenance_runs is None:
                maintenance_runs = self.client.list_runs(
                    policy.maintenance_repository,
                    policy.maintenance_workflow,
                    event="workflow_dispatch",
                    per_page=20,
                )
            try:
                maintenance_run = self._matching_maintenance_run(
                    policy, record, maintenance_runs
                )
                requested_at = _parse_time(automation.get("dispatch_requested_at"))
            except AutoRecoveryError as exc:
                self._escalate(record, str(exc))
                continue
            age = self.now().astimezone(UTC) - requested_at
            if maintenance_run is None:
                if age > timedelta(minutes=policy.discovery_minutes):
                    self._escalate(record, "maintenance_run_not_found")
                continue
            maintenance_id = maintenance_run.get("id")
            if not isinstance(maintenance_id, int):
                self._escalate(record, "maintenance_run_id_invalid")
                continue
            if maintenance_run.get("status") != "completed":
                if age > timedelta(minutes=policy.timeout_minutes):
                    self._escalate(record, "maintenance_run_timed_out")
                else:
                    self._update(
                        record,
                        phase="maintenance_running",
                        maintenance_run_id=maintenance_id,
                        maintenance_run_url=maintenance_run.get("html_url"),
                    )
                continue
            if maintenance_run.get("conclusion") != "success":
                self._escalate(
                    record,
                    f"maintenance_failed:{maintenance_run.get('conclusion') or 'unknown'}",
                )
                continue
            record = self._update(
                record,
                phase="maintenance_succeeded",
                maintenance_run_id=maintenance_id,
                maintenance_run_url=maintenance_run.get("html_url"),
                maintenance_completed_at=self.now().astimezone(UTC).isoformat(),
            )
            self._request_rerun(target, policy, record)
