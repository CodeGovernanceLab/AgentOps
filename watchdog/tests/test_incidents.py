from __future__ import annotations

import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path

from watchdog.incidents import IncidentStore, build_incident
from watchdog.redaction import markdown_text, redact_text


NOW = datetime(2026, 8, 27, 0, 0, tzinfo=UTC)


def incident_record() -> dict[str, object]:
    return build_incident(
        repository="Example/Repo",
        workflow="scheduled.yml",
        workflow_name="Scheduled example",
        run={
            "id": 100,
            "event": "schedule",
            "conclusion": "failure",
            "run_attempt": 1,
            "created_at": "2026-08-26T23:30:00+00:00",
            "html_url": "https://github.test/runs/100",
        },
        jobs={
            "total_count": 1,
            "jobs": [
                {
                    "name": "job",
                    "runner_name": "private-host",
                    "labels": ["self-hosted"],
                    "steps": [{"number": 1, "name": "step", "conclusion": "failure"}],
                }
            ],
        },
        kind="workflow_execution_failed",
        observed_at=NOW,
    )


class RedactionTests(unittest.TestCase):
    def test_secret_patterns_and_markdown_controls_are_removed(self) -> None:
        text = "token=github_pat_abcdefghijklmnopqrstuvwxyz123456 @ops <!-- hidden -->"
        quoted = '{"api_key": "sk-quoted-secret", "status": "bad"}'
        spaced = "api_key sk-spaced-secret"

        self.assertNotIn("github_pat_", redact_text(text))
        rendered = markdown_text(text)
        self.assertNotIn("sk-quoted-secret", redact_text(quoted))
        self.assertNotIn("sk-spaced-secret", redact_text(spaced))
        self.assertNotIn("<!--", rendered)
        self.assertNotIn("@ops", rendered)

    def test_incident_contains_only_selected_job_fields(self) -> None:
        serialized = json.dumps(incident_record())

        self.assertNotIn("runner_name", serialized)
        self.assertNotIn("private-host", serialized)
        self.assertNotIn("labels", serialized)


class IncidentStoreTests(unittest.TestCase):
    def test_enqueue_is_deduplicated_and_preserves_worker_state(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = IncidentStore(Path(tmp) / "incidents")
            first, created = store.enqueue(incident_record())
            self.assertTrue(created)
            store.update(str(first["incident_id"]), {"status": "diagnosed", "issue_number": 42})

            second, created = store.enqueue(incident_record())

            self.assertFalse(created)
            self.assertEqual("diagnosed", second["status"])
            self.assertEqual(42, second["issue_number"])

    def test_claim_is_bounded_and_atomic(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            store = IncidentStore(Path(tmp) / "incidents")
            store.enqueue(incident_record())

            claimed = store.claim_next(now=NOW, max_attempts=2)

            self.assertIsNotNone(claimed)
            assert claimed is not None
            self.assertEqual("processing", claimed["status"])
            self.assertEqual(1, claimed["attempts"])
            self.assertIsNone(store.claim_next(now=NOW, max_attempts=2))


if __name__ == "__main__":
    unittest.main()
