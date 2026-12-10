from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path

from watchdog.incidents import IncidentStore, build_incident
from watchdog.watchdog import (
    Config,
    Decision,
    GitHubError,
    StateStore,
    Watchdog,
    WatchdogError,
    WorkflowTarget,
    evaluate_jobs,
    evaluate_diagnostic_run,
    evaluate_run,
    load_config,
)


NOW = datetime(2026, 8, 27, 0, 0, tzinfo=UTC)
TARGET = WorkflowTarget("Example/Repo", "scheduled.yml", "Scheduled example")


def failed_run(run_id: int = 100, **overrides: object) -> dict[str, object]:
    run: dict[str, object] = {
        "id": run_id,
        "event": "schedule",
        "status": "completed",
        "conclusion": "failure",
        "run_attempt": 1,
        "created_at": (NOW - timedelta(minutes=30)).isoformat(),
        "html_url": f"https://github.test/runs/{run_id}",
    }
    run.update(overrides)
    return run


def make_config(*, alert_after_failures: int = 3) -> Config:
    return Config(
        alert_repository="Example/ActionsReliabilityController",
        grace_minutes=15,
        lookback_hours=24,
        api_attempts=3,
        alert_after_failures=alert_after_failures,
        workflows=(TARGET,),
    )


class FakeClient:
    def __init__(
        self,
        *,
        run: dict[str, object] | None = None,
        jobs: dict[str, object] | None = None,
        run_lists: list[list[dict[str, object]]] | None = None,
        rerun_error: GitHubError | None = None,
    ) -> None:
        self.run = run or failed_run()
        self.jobs = jobs or {"total_count": 1, "jobs": [{"steps": []}]}
        self.run_lists = run_lists or [[self.run], [self.run]]
        self.rerun_error = rerun_error
        self.reruns: list[tuple[str, int]] = []
        self.alerts: list[dict[str, object]] = []
        self.repeated_alerts: list[dict[str, object]] = []
        self.open_markers: dict[str, int] = {}
        self.closed_alerts: list[tuple[str, int, str]] = []
        self.comments: list[tuple[str, int, str]] = []
        self.list_calls = 0

    def list_workflow_runs(self, _target: WorkflowTarget) -> list[dict[str, object]]:
        index = min(self.list_calls, len(self.run_lists) - 1)
        self.list_calls += 1
        return self.run_lists[index]

    def get_run(self, _repository: str, _run_id: int) -> dict[str, object]:
        return self.run

    def get_jobs(self, _repository: str, _run_id: int) -> dict[str, object]:
        return self.jobs

    def rerun(self, repository: str, run_id: int) -> None:
        if self.rerun_error:
            raise self.rerun_error
        self.reruns.append((repository, run_id))

    def ensure_alert_issue(self, **kwargs: object) -> tuple[int, bool]:
        marker = str(kwargs.get("marker") or "")
        if marker and marker in self.open_markers:
            self.repeated_alerts.append(kwargs)
            return self.open_markers[marker], False
        self.alerts.append(kwargs)
        self.open_markers[marker] = 42
        return 42, True

    def close_alert_issue(self, repository: str, issue_number: int, message: str) -> None:
        self.closed_alerts.append((repository, issue_number, message))

    def comment_issue(self, repository: str, issue_number: int, message: str) -> None:
        self.comments.append((repository, issue_number, message))


class PolicyTests(unittest.TestCase):
    def test_only_first_attempt_scheduled_completed_failure_is_eligible(self) -> None:
        decision = evaluate_run(
            failed_run(),
            now=NOW,
            grace=timedelta(minutes=15),
            lookback=timedelta(hours=24),
        )
        self.assertEqual(Decision(True, "needs_job_proof"), decision)

        for field, value, reason in [
            ("event", "workflow_dispatch", "not_schedule"),
            ("status", "in_progress", "not_completed_failure"),
            ("conclusion", "cancelled", "not_completed_failure"),
            ("run_attempt", 2, "not_first_attempt"),
        ]:
            with self.subTest(field=field):
                decision = evaluate_run(
                    failed_run(**{field: value}),
                    now=NOW,
                    grace=timedelta(minutes=15),
                    lookback=timedelta(hours=24),
                )
                self.assertEqual(reason, decision.reason)
                self.assertFalse(decision.eligible)

    def test_grace_and_lookback_are_enforced(self) -> None:
        within_grace = failed_run(created_at=(NOW - timedelta(minutes=14)).isoformat())
        expired = failed_run(created_at=(NOW - timedelta(hours=25)).isoformat())

        self.assertEqual(
            "within_grace_period",
            evaluate_run(
                within_grace,
                now=NOW,
                grace=timedelta(minutes=15),
                lookback=timedelta(hours=24),
            ).reason,
        )
        self.assertEqual(
            "outside_lookback",
            evaluate_run(
                expired,
                now=NOW,
                grace=timedelta(minutes=15),
                lookback=timedelta(hours=24),
            ).reason,
        )

    def test_diagnosis_accepts_later_attempt_without_granting_rerun(self) -> None:
        run = failed_run(run_attempt=2)
        diagnosis = evaluate_diagnostic_run(
            run,
            now=NOW,
            grace=timedelta(minutes=15),
            lookback=timedelta(hours=24),
        )

        self.assertEqual(Decision(True, "diagnosis_candidate"), diagnosis)
        self.assertEqual(
            "not_first_attempt",
            evaluate_run(
                run,
                now=NOW,
                grace=timedelta(minutes=15),
                lookback=timedelta(hours=24),
            ).reason,
        )

    def test_job_proof_requires_complete_zero_step_payload(self) -> None:
        self.assertTrue(evaluate_jobs({"total_count": 0, "jobs": []}).eligible)
        self.assertTrue(
            evaluate_jobs({"total_count": 1, "jobs": [{"steps": []}]}).eligible
        )
        self.assertEqual(
            "workflow_steps_present",
            evaluate_jobs(
                {"total_count": 1, "jobs": [{"steps": [{"name": "Checkout"}]}]}
            ).reason,
        )
        self.assertEqual(
            "incomplete_jobs_payload",
            evaluate_jobs({"total_count": 2, "jobs": [{"steps": []}]}).reason,
        )


class WatchdogTests(unittest.TestCase):
    def test_old_bookkeeping_is_pruned(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = StateStore(Path(tmp) / "state.json")
            old = (NOW - timedelta(days=30)).isoformat()
            store.save({
                "version": 1,
                "handled_runs": {
                    "1": {"rerun_requested_at": old},
                    "2": {"rerun_requested_at": old, "alert_close_pending": 42},
                },
                "failures": {
                    "3": {"updated_at": old, "count": 1},
                    "4": {"updated_at": old, "count": 2, "issue_number": 42},
                },
            })
            watchdog = Watchdog(
                config=make_config(),
                client=FakeClient(),  # type: ignore[arg-type]
                state_store=store,
                now=lambda: NOW,
            )
            watchdog._prune_state()
            state = store.load()
            self.assertEqual({"2"}, set(state["handled_runs"]))
            self.assertEqual({"4"}, set(state["failures"]))

    def make_store(self, root: Path) -> StateStore:
        return StateStore(root / "state.json")

    def test_safe_candidate_is_rerun_once_and_persisted(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.make_store(Path(tmp))
            client = FakeClient()
            watchdog = Watchdog(
                config=make_config(),
                client=client,  # type: ignore[arg-type]
                state_store=store,
                now=lambda: NOW,
            )

            self.assertEqual(0, watchdog.run())
            self.assertEqual([("Example/Repo", 100)], client.reruns)

            second = Watchdog(
                config=make_config(),
                client=client,  # type: ignore[arg-type]
                state_store=store,
                now=lambda: NOW,
            )
            self.assertEqual(0, second.run())
            self.assertEqual([("Example/Repo", 100)], client.reruns)

    def test_started_workflow_is_never_rerun(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            client = FakeClient(
                jobs={"total_count": 1, "jobs": [{"steps": [{"name": "Business"}]}]}
            )
            watchdog = Watchdog(
                config=make_config(),
                client=client,  # type: ignore[arg-type]
                state_store=self.make_store(Path(tmp)),
                now=lambda: NOW,
            )

            self.assertEqual(0, watchdog.run())
            self.assertEqual([], client.reruns)

    def test_started_workflow_queues_one_deduplicated_incident(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            incidents = IncidentStore(root / "incidents")
            jobs = {
                "total_count": 1,
                "jobs": [
                    {
                        "name": "business",
                        "status": "completed",
                        "conclusion": "failure",
                        "runner_name": "must-not-be-persisted",
                        "steps": [
                            {
                                "number": 1,
                                "name": "Business",
                                "status": "completed",
                                "conclusion": "failure",
                            }
                        ],
                    }
                ],
            }
            client = FakeClient(jobs=jobs)
            for _ in range(2):
                watchdog = Watchdog(
                    config=make_config(),
                    client=client,  # type: ignore[arg-type]
                    state_store=self.make_store(root),
                    incident_store=incidents,
                    now=lambda: NOW,
                )
                self.assertEqual(0, watchdog.run())

            records = incidents.list_records()
            self.assertEqual(1, len(records))
            self.assertEqual("pending", records[0]["status"])
            self.assertEqual(42, records[0]["issue_number"])
            self.assertNotIn("runner_name", json.dumps(records[0]))
            self.assertEqual(1, len(client.alerts))
            self.assertEqual([], client.reruns)

    def test_diagnosis_is_published_once(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            incidents = IncidentStore(root / "incidents")
            record = build_incident(
                repository=TARGET.repository,
                workflow=TARGET.workflow,
                workflow_name=TARGET.name,
                run=failed_run(),
                jobs={"total_count": 1, "jobs": [{"steps": [{"name": "Business"}]}]},
                kind="workflow_execution_failed",
                observed_at=NOW,
            )
            record.update(
                {
                    "status": "diagnosed",
                    "issue_number": 42,
                    "diagnosis": {
                        "classification": "business_logic",
                        "recommended_action": "manual_investigation",
                        "confidence": 0.8,
                        "summary": "业务步骤失败",
                        "evidence": ["Business step failed"],
                        "operator_steps": ["检查业务输入"],
                    },
                }
            )
            incidents.enqueue(record)
            client = FakeClient(
                jobs={"total_count": 1, "jobs": [{"steps": [{"name": "Business"}]}]}
            )

            for _ in range(2):
                watchdog = Watchdog(
                    config=make_config(),
                    client=client,  # type: ignore[arg-type]
                    state_store=self.make_store(root),
                    incident_store=incidents,
                    now=lambda: NOW,
                )
                self.assertEqual(0, watchdog.run())

            self.assertEqual(1, len(client.comments))
            self.assertIn("CodexGateway 自动诊断", client.comments[0][2])

    def test_newer_success_closes_incident(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            incidents = IncidentStore(root / "incidents")
            record = build_incident(
                repository=TARGET.repository,
                workflow=TARGET.workflow,
                workflow_name=TARGET.name,
                run=failed_run(),
                jobs={"total_count": 1, "jobs": [{"steps": [{"name": "Business"}]}]},
                kind="workflow_execution_failed",
                observed_at=NOW,
            )
            record["issue_number"] = 42
            incidents.enqueue(record)
            recovered = failed_run(
                101,
                status="completed",
                conclusion="success",
                created_at=(NOW - timedelta(minutes=10)).isoformat(),
            )
            client = FakeClient(run=recovered, run_lists=[[recovered]])
            watchdog = Watchdog(
                config=make_config(),
                client=client,  # type: ignore[arg-type]
                state_store=self.make_store(root),
                incident_store=incidents,
                now=lambda: NOW,
            )

            self.assertEqual(0, watchdog.run())
            self.assertEqual(1, len(client.closed_alerts))
            self.assertEqual("recovered", incidents.list_records()[0]["status"])

    def test_newer_run_race_prevents_rerun(self) -> None:
        old = failed_run(100)
        newer = failed_run(101, created_at=(NOW - timedelta(minutes=20)).isoformat())
        with tempfile.TemporaryDirectory() as tmp:
            client = FakeClient(run=old, run_lists=[[old], [newer, old]])
            watchdog = Watchdog(
                config=make_config(),
                client=client,  # type: ignore[arg-type]
                state_store=self.make_store(Path(tmp)),
                now=lambda: NOW,
            )

            self.assertEqual(0, watchdog.run())
            self.assertEqual([], client.reruns)

    def test_dry_run_does_not_mutate_or_write_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            client = FakeClient()
            watchdog = Watchdog(
                config=make_config(),
                client=client,  # type: ignore[arg-type]
                state_store=StateStore(state_path),
                dry_run=True,
                now=lambda: NOW,
            )

            self.assertEqual(0, watchdog.run())
            self.assertEqual([], client.reruns)
            self.assertFalse(state_path.exists())

    def test_dry_run_does_not_queue_started_failure(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            incidents_path = root / "incidents"
            client = FakeClient(
                jobs={"total_count": 1, "jobs": [{"steps": [{"name": "Business"}]}]}
            )
            watchdog = Watchdog(
                config=make_config(),
                client=client,  # type: ignore[arg-type]
                state_store=self.make_store(root),
                incident_store=IncidentStore(incidents_path),
                dry_run=True,
                now=lambda: NOW,
            )

            self.assertEqual(0, watchdog.run())
            self.assertFalse(incidents_path.exists())
            self.assertEqual([], client.alerts)

    def test_repeated_rerun_failure_opens_deduplicated_alert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = self.make_store(Path(tmp))
            client = FakeClient(rerun_error=GitHubError("rerun forbidden"))
            watchdog = Watchdog(
                config=make_config(alert_after_failures=1),
                client=client,  # type: ignore[arg-type]
                state_store=store,
                now=lambda: NOW,
            )

            self.assertEqual(1, watchdog.run())
            self.assertEqual(1, len(client.alerts))
            state = store.load()
            self.assertEqual(42, state["failures"]["100"]["issue_number"])


class ConfigurationTests(unittest.TestCase):
    def test_example_config_has_unique_explicit_targets(self) -> None:
        root = Path(__file__).resolve().parents[1]
        config = load_config(root / "conf/workflows.json")
        keys = {(target.repository, target.workflow) for target in config.workflows}

        self.assertEqual(1, len(config.workflows))
        self.assertEqual(1, len(keys))
        self.assertEqual("Example/Repo", config.alert_repository)
        self.assertEqual("Example/Repo", config.workflows[0].repository)
        self.assertEqual("scheduled.yml", config.workflows[0].workflow)

    def test_invalid_or_duplicate_targets_are_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(
                json.dumps(
                    {
                        "alert_repository": "Example/ActionsReliabilityController",
                        "workflows": [
                            {
                                "repository": "Example/Repo",
                                "workflow": "scheduled.yml",
                                "name": "one",
                            },
                            {
                                "repository": "Example/Repo",
                                "workflow": "scheduled.yml",
                                "name": "two",
                            },
                        ],
                    }
                ),
                encoding="utf-8",
            )

            with self.assertRaises(WatchdogError):
                load_config(path)

    def test_numeric_settings_are_bounded_and_reject_bools(self) -> None:
        base = {
            "alert_repository": "Example/ActionsReliabilityController",
            "workflows": [
                {"repository": "Example/Repo", "workflow": "scheduled.yml", "name": "one"}
            ],
        }
        # `True` is an int in Python, so a bare range check accepts it as 1.
        for field, value in [
            ("grace_minutes", 0),
            ("grace_minutes", 181),
            ("grace_minutes", True),
            ("lookback_hours", "24"),
        ]:
            with self.subTest(field=field, value=value), tempfile.TemporaryDirectory() as tmp:
                path = Path(tmp) / "config.json"
                path.write_text(json.dumps({**base, field: value}), encoding="utf-8")

                with self.assertRaises(WatchdogError):
                    load_config(path)


if __name__ == "__main__":
    unittest.main()
