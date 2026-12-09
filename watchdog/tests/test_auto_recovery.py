from __future__ import annotations

import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from watchdog.auto_recovery import (
    AutoRecoveryManager,
    RecoveryPolicy,
    evaluate_recovery_candidate,
    load_recovery_policies,
)
from watchdog.incidents import IncidentStore, build_incident
from watchdog.watchdog import Config, GitHubError, StateStore, Watchdog, WorkflowTarget


NOW = datetime(2026, 8, 27, 6, 0, tzinfo=UTC)
ROOT = Path(__file__).resolve().parents[1]
POLICY_FIXTURE = ROOT / "tests" / "fixtures" / "recovery-policy.json"
TARGET = WorkflowTarget(
    "Example/Repo",
    "scheduled.yml",
    "广州 - 12345 自动化举报任务",
)


def source_run(**overrides: object) -> dict[str, Any]:
    run: dict[str, Any] = {
        "id": 33035986901,
        "event": "schedule",
        "status": "completed",
        "conclusion": "failure",
        "run_attempt": 1,
        "created_at": (NOW - timedelta(hours=1)).isoformat(),
        "html_url": "https://github.test/runs/33035986901",
    }
    run.update(overrides)
    return run


def exact_jobs(policy: RecoveryPolicy) -> dict[str, Any]:
    jobs = [
        {
            "name": job.name,
            "status": "completed",
            "conclusion": job.conclusion,
            "steps": [
                {
                    "number": index,
                    "name": step.name,
                    "status": "completed",
                    "conclusion": step.conclusion,
                }
                for index, step in enumerate(job.steps, start=1)
            ],
        }
        for job in policy.jobs
    ]
    return {"total_count": len(jobs), "jobs": jobs}


def queued_incident(store: IncidentStore, policy: RecoveryPolicy) -> dict[str, Any]:
    record = build_incident(
        repository=policy.repository,
        workflow=policy.source_workflow,
        workflow_name=TARGET.name,
        run=source_run(),
        jobs=exact_jobs(policy),
        kind="workflow_execution_failed",
        observed_at=NOW,
    )
    record["issue_number"] = 3
    stored, _ = store.enqueue(record)
    return stored


class FakeClient:
    def __init__(self, policy: RecoveryPolicy) -> None:
        self.policy = policy
        self.run = source_run()
        self.jobs = exact_jobs(policy)
        self.schedule_runs = [self.run]
        self.maintenance_runs: list[dict[str, Any]] = []
        self.maintenance_queries: list[tuple[str, str]] = []
        self.dispatches: list[tuple[str, str, str, dict[str, str]]] = []
        self.reruns: list[tuple[str, int]] = []
        self.comments: list[tuple[str, int, str]] = []
        self.alerts: list[dict[str, object]] = []
        self.repeated_alerts: list[dict[str, object]] = []
        self.open_markers: dict[str, int] = {}
        self.closed_alerts: list[tuple[str, int, str]] = []
        self.dispatch_error: RuntimeError | None = None
        self.rerun_error: RuntimeError | None = None

    def list_workflow_runs(self, _target: WorkflowTarget) -> list[dict[str, Any]]:
        return self.schedule_runs

    def list_runs(
        self,
        repository: str,
        workflow: str,
        *,
        event: str,
        per_page: int = 20,
    ) -> list[dict[str, Any]]:
        self.assert_query(event, per_page)
        self.maintenance_queries.append((repository, workflow))
        return self.maintenance_runs

    @staticmethod
    def assert_query(event: str, per_page: int) -> None:
        if event != "workflow_dispatch" or per_page != 20:
            raise AssertionError("unexpected maintenance query")

    def get_run(self, _repository: str, _run_id: int) -> dict[str, Any]:
        return self.run

    def get_jobs(self, _repository: str, _run_id: int) -> dict[str, Any]:
        return self.jobs

    def dispatch_workflow(
        self,
        repository: str,
        workflow: str,
        *,
        ref: str,
        inputs: dict[str, str],
    ) -> None:
        if self.dispatch_error:
            raise self.dispatch_error
        self.dispatches.append((repository, workflow, ref, inputs))

    def rerun(self, repository: str, run_id: int) -> None:
        if self.rerun_error:
            raise self.rerun_error
        self.reruns.append((repository, run_id))

    def comment_issue(self, repository: str, issue_number: int, message: str) -> None:
        self.comments.append((repository, issue_number, message))

    def ensure_alert_issue(self, **kwargs: object) -> tuple[int, bool]:
        marker = str(kwargs.get("marker") or "")
        if marker and marker in self.open_markers:
            self.repeated_alerts.append(kwargs)
            return self.open_markers[marker], False
        self.alerts.append(kwargs)
        self.open_markers[marker] = 3
        return 3, True

    def close_alert_issue(self, repository: str, issue_number: int, message: str) -> None:
        self.closed_alerts.append((repository, issue_number, message))


def make_manager(
    policy: RecoveryPolicy,
    store: IncidentStore,
    client: FakeClient,
    *,
    now: datetime = NOW,
    dry_run: bool = False,
    events: list[tuple[str, dict[str, object]]] | None = None,
) -> AutoRecoveryManager:
    captured = events if events is not None else []

    def emit(event: str, **fields: object) -> None:
        captured.append((event, fields))

    return AutoRecoveryManager(
        policies=(policy,),
        store=store,
        client=client,
        alert_repository="Example/ActionsReliabilityController",
        dry_run=dry_run,
        emit=emit,
        now=lambda: now,
    )


class RecoveryProofTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        policies = load_recovery_policies(POLICY_FIXTURE)
        cls.policy = policies[0]

    def test_production_config_ships_no_external_maintenance_policy(self) -> None:
        # The home tunnel and HomeNetworkControlPlane are retired, so the shipped
        # policy list must stay empty; otherwise the watchdog would dispatch a
        # maintenance workflow that no longer exists.
        production = load_recovery_policies(ROOT / "conf" / "recovery-policies.json")

        self.assertEqual((), production)

    def test_fixture_policy_is_single_and_exact(self) -> None:
        policies = load_recovery_policies(POLICY_FIXTURE)

        self.assertEqual(1, len(policies))
        self.assertEqual("example-browser-tunnel", policies[0].policy_id)
        self.assertTrue(
            evaluate_recovery_candidate(
                policies[0], source_run(), exact_jobs(policies[0])
            ).eligible
        )

    def test_any_business_execution_or_shape_change_fails_closed(self) -> None:
        for mutation, reason_prefix in [
            ("business_executed", "unexpected_step_result"),
            ("extra_step", "unexpected_step_set"),
            ("extra_job", "unexpected_job_set"),
        ]:
            with self.subTest(mutation=mutation):
                jobs = exact_jobs(self.policy)
                if mutation == "business_executed":
                    business = next(
                        step
                        for step in jobs["jobs"][1]["steps"]
                        if step["name"] == "执行举报脚本"
                    )
                    business["conclusion"] = "success"
                elif mutation == "extra_step":
                    jobs["jobs"][1]["steps"].append(
                        {
                            "name": "unexpected",
                            "status": "completed",
                            "conclusion": "success",
                        }
                    )
                else:
                    jobs["jobs"].append(
                        {
                            "name": "unexpected",
                            "status": "completed",
                            "conclusion": "success",
                            "steps": [],
                        }
                    )
                    jobs["total_count"] = 3
                decision = evaluate_recovery_candidate(self.policy, source_run(), jobs)
                self.assertFalse(decision.eligible)
                self.assertTrue(decision.reason.startswith(reason_prefix))

    def test_second_attempt_is_never_eligible(self) -> None:
        decision = evaluate_recovery_candidate(
            self.policy,
            source_run(run_attempt=2),
            exact_jobs(self.policy),
        )

        self.assertFalse(decision.eligible)
        self.assertEqual("not_first_attempt", decision.reason)


class AutoRecoveryStateMachineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls.policy = load_recovery_policies(POLICY_FIXTURE)[0]

    def test_exact_failure_dispatches_fixed_maintenance_only_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = IncidentStore(Path(tmp) / "incidents")
            record = queued_incident(store, self.policy)
            client = FakeClient(self.policy)
            manager = make_manager(self.policy, store, client)

            manager.consider(TARGET, client.run, client.jobs)
            manager.consider(TARGET, client.run, client.jobs)

            self.assertEqual(1, len(client.dispatches))
            repository, workflow, ref, inputs = client.dispatches[0]
            self.assertEqual(self.policy.maintenance_repository, repository)
            self.assertEqual(self.policy.maintenance_workflow, workflow)
            self.assertEqual("main", ref)
            self.assertEqual(record["incident_id"], inputs["incident_id"])
            stored = store.get(str(record["incident_id"]))
            self.assertEqual("maintenance_waiting", stored["automation"]["phase"])

    def test_watchdog_records_issue_before_dispatching_maintenance(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            store = IncidentStore(root / "incidents")
            client = FakeClient(self.policy)
            config = Config(
                alert_repository="Example/ActionsReliabilityController",
                grace_minutes=15,
                lookback_hours=24,
                api_attempts=3,
                alert_after_failures=3,
                workflows=(TARGET,),
            )
            watchdog = Watchdog(
                config=config,
                client=client,
                state_store=StateStore(root / "state.json"),
                incident_store=store,
                recovery_policies=(self.policy,),
                now=lambda: NOW,
            )

            self.assertEqual(0, watchdog.run())

            self.assertEqual(1, len(client.alerts))
            self.assertEqual(1, len(client.dispatches))
            record = store.list_records()[0]
            self.assertEqual(3, record["issue_number"])
            self.assertEqual("maintenance_waiting", record["automation"]["phase"])

    def test_source_grace_and_lookback_block_dispatch(self) -> None:
        for age, expected_reason in [
            (timedelta(minutes=14), "within_source_grace_period"),
            (timedelta(minutes=1441), "source_outside_lookback"),
        ]:
            with self.subTest(reason=expected_reason), tempfile.TemporaryDirectory() as tmp:
                store = IncidentStore(Path(tmp) / "incidents")
                queued_incident(store, self.policy)
                client = FakeClient(self.policy)
                client.run = source_run(created_at=(NOW - age).isoformat())
                client.schedule_runs = [client.run]
                events: list[tuple[str, dict[str, object]]] = []
                manager = make_manager(
                    self.policy,
                    store,
                    client,
                    events=events,
                )

                manager.consider(TARGET, client.run, client.jobs)

                self.assertEqual([], client.dispatches)
                self.assertEqual(expected_reason, events[-1][1]["reason"])

    def test_successful_maintenance_rechecks_and_reruns_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = IncidentStore(Path(tmp) / "incidents")
            record = queued_incident(store, self.policy)
            client = FakeClient(self.policy)
            manager = make_manager(self.policy, store, client)
            manager.consider(TARGET, client.run, client.jobs)
            incident_id = str(record["incident_id"])
            client.maintenance_runs = [
                {
                    "id": 501,
                    "event": "workflow_dispatch",
                    "display_title": f"{self.policy.run_name_prefix} {incident_id}",
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": NOW.isoformat(),
                    "html_url": "https://github.test/runs/501",
                }
            ]

            manager.reconcile(TARGET)
            manager.reconcile(TARGET)

            self.assertEqual([(self.policy.repository, 33035986901)], client.reruns)
            self.assertEqual(
                [
                    (
                        self.policy.maintenance_repository,
                        self.policy.maintenance_workflow,
                    )
                ],
                client.maintenance_queries,
            )
            stored = store.get(incident_id)
            self.assertEqual("rerun_requested", stored["automation"]["phase"])

    def test_failed_maintenance_escalates_without_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = IncidentStore(Path(tmp) / "incidents")
            record = queued_incident(store, self.policy)
            client = FakeClient(self.policy)
            manager = make_manager(self.policy, store, client)
            manager.consider(TARGET, client.run, client.jobs)
            incident_id = str(record["incident_id"])
            client.maintenance_runs = [
                {
                    "id": 502,
                    "event": "workflow_dispatch",
                    "display_title": f"{self.policy.run_name_prefix} {incident_id}",
                    "status": "completed",
                    "conclusion": "failure",
                    "created_at": NOW.isoformat(),
                }
            ]

            manager.reconcile(TARGET)
            manager.reconcile(TARGET)

            self.assertEqual([], client.reruns)
            stored = store.get(incident_id)
            self.assertEqual("escalated", stored["automation"]["phase"])
            self.assertIn("maintenance_failed", stored["automation"]["escalation_reason"])

    def test_ambiguous_dispatch_is_not_repeated(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = IncidentStore(Path(tmp) / "incidents")
            record = queued_incident(store, self.policy)
            store.update(
                str(record["incident_id"]),
                {
                    "automation": {
                        "policy_id": self.policy.policy_id,
                        "phase": "dispatching",
                        "dispatch_requested_at": NOW.isoformat(),
                    }
                },
            )
            client = FakeClient(self.policy)
            manager = make_manager(
                self.policy,
                store,
                client,
                now=NOW + timedelta(minutes=16),
            )

            manager.reconcile(TARGET)
            manager.consider(TARGET, client.run, client.jobs)

            self.assertEqual([], client.dispatches)
            stored = store.get(str(record["incident_id"]))
            self.assertEqual("escalated", stored["automation"]["phase"])
            self.assertEqual(
                "maintenance_run_not_found",
                stored["automation"]["escalation_reason"],
            )

    def test_rerun_request_failure_is_never_retried(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = IncidentStore(Path(tmp) / "incidents")
            record = queued_incident(store, self.policy)
            client = FakeClient(self.policy)
            client.rerun_error = GitHubError("ambiguous failure")
            manager = make_manager(self.policy, store, client)
            manager.consider(TARGET, client.run, client.jobs)
            incident_id = str(record["incident_id"])
            client.maintenance_runs = [
                {
                    "id": 503,
                    "event": "workflow_dispatch",
                    "display_title": f"{self.policy.run_name_prefix} {incident_id}",
                    "status": "completed",
                    "conclusion": "success",
                    "created_at": NOW.isoformat(),
                }
            ]

            manager.reconcile(TARGET)
            manager.reconcile(TARGET)

            self.assertEqual([], client.reruns)
            stored = store.get(incident_id)
            self.assertEqual("escalated", stored["automation"]["phase"])
            self.assertIn("rerun_request_failed", stored["automation"]["escalation_reason"])

    def test_dry_run_emits_without_state_or_dispatch(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = IncidentStore(Path(tmp) / "incidents")
            client = FakeClient(self.policy)
            events: list[tuple[str, dict[str, object]]] = []
            manager = make_manager(
                self.policy,
                store,
                client,
                dry_run=True,
                events=events,
            )

            manager.consider(TARGET, client.run, client.jobs)

            self.assertEqual([], client.dispatches)
            self.assertFalse((Path(tmp) / "incidents").exists())
            self.assertEqual("auto_recovery_would_dispatch", events[0][0])


if __name__ == "__main__":
    unittest.main()
