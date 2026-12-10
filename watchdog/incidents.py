from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Iterator

from .persist import write_json_atomic
from .redaction import markdown_text, redact_text


INCIDENT_ID_PATTERN = re.compile(r"^[a-f0-9]{24}$")

# The record's status alphabet. Four modules read or write these strings, so a
# typo in one of them would not fail: the record would simply stop matching
# every branch that looks for it. Naming them turns that into an ImportError.
STATUS_PENDING = "pending"
STATUS_PROCESSING = "processing"
STATUS_RETRY_WAIT = "retry_wait"
STATUS_DIAGNOSED = "diagnosed"
STATUS_MANUAL = "manual"
STATUS_RECOVERED = "recovered"
CLAIMABLE_STATUSES = frozenset({STATUS_PENDING, STATUS_RETRY_WAIT})


class IncidentStoreError(RuntimeError):
    """Raised when an incident record cannot be handled safely."""


def summarize_jobs(payload: dict[str, Any]) -> dict[str, Any]:
    jobs = payload.get("jobs")
    total_count = payload.get("total_count")
    if not isinstance(jobs, list) or not isinstance(total_count, int):
        raise IncidentStoreError("jobs payload is invalid")

    summarized_jobs: list[dict[str, Any]] = []
    step_count = 0
    for job in jobs[:100]:
        if not isinstance(job, dict):
            continue
        summarized_steps: list[dict[str, Any]] = []
        steps = job.get("steps")
        if isinstance(steps, list):
            for step in steps[:100]:
                if not isinstance(step, dict):
                    continue
                summarized_steps.append(
                    {
                        "number": step.get("number") if isinstance(step.get("number"), int) else None,
                        "name": redact_text(step.get("name"), maximum=200),
                        "status": redact_text(step.get("status"), maximum=40),
                        "conclusion": redact_text(step.get("conclusion"), maximum=40),
                    }
                )
            step_count += len(summarized_steps)
        summarized_jobs.append(
            {
                "name": redact_text(job.get("name"), maximum=200),
                "status": redact_text(job.get("status"), maximum=40),
                "conclusion": redact_text(job.get("conclusion"), maximum=40),
                "started_at": redact_text(job.get("started_at"), maximum=64),
                "completed_at": redact_text(job.get("completed_at"), maximum=64),
                "steps": summarized_steps,
            }
        )
    return {
        "total_count": total_count,
        "included_jobs": len(summarized_jobs),
        "step_count": step_count,
        "jobs": summarized_jobs,
    }


def make_incident_id(repository: str, workflow: str, run_id: int, run_attempt: int) -> str:
    key = f"{repository}:{workflow}:{run_id}:{run_attempt}".encode("utf-8")
    return hashlib.sha256(key).hexdigest()[:24]


def build_incident(
    *,
    repository: str,
    workflow: str,
    workflow_name: str,
    run: dict[str, Any],
    jobs: dict[str, Any],
    kind: str,
    observed_at: datetime,
    error: object = "",
) -> dict[str, Any]:
    run_id = run.get("id")
    if not isinstance(run_id, int):
        raise IncidentStoreError("run id is invalid")
    run_attempt = run.get("run_attempt")
    if not isinstance(run_attempt, int) or run_attempt < 1:
        run_attempt = 1
    return {
        "version": 1,
        "incident_id": make_incident_id(repository, workflow, run_id, run_attempt),
        "status": STATUS_PENDING,
        "kind": redact_text(kind, maximum=80),
        "repository": repository,
        "workflow": workflow,
        "workflow_name": redact_text(workflow_name, maximum=200),
        "run_id": run_id,
        "run_attempt": run_attempt,
        "run_url": redact_text(run.get("html_url"), maximum=500),
        "event": redact_text(run.get("event"), maximum=40),
        "conclusion": redact_text(run.get("conclusion"), maximum=40),
        "run_created_at": redact_text(run.get("created_at"), maximum=64),
        "observed_at": observed_at.astimezone(UTC).isoformat(),
        "last_observed_at": observed_at.astimezone(UTC).isoformat(),
        "attempts": 0,
        "error": redact_text(error, maximum=1200),
        "jobs": summarize_jobs(jobs),
    }


def incident_marker(record: dict[str, Any]) -> str:
    incident_id = str(record.get("incident_id") or "")
    if not INCIDENT_ID_PATTERN.fullmatch(incident_id):
        raise IncidentStoreError("incident id is invalid")
    return f"<!-- agentops-watchdog-incident:v1:{incident_id} -->"


def coalesce_key(repository: str, workflow: str) -> str:
    """Stable id for one repository/workflow failure shape.

    The per-run incident id folds in the run id and attempt, so it can never
    match the marker of an issue opened by an earlier run: every failure opened
    its own issue, and one workflow that failed twice a day left a hundred of
    them. This key ignores the run, so a repeating failure keeps landing on the
    issue that is already open for it.
    """

    return hashlib.sha256(f"{repository}:{workflow}".encode("utf-8")).hexdigest()[:24]


def coalesce_marker(repository: str, workflow: str) -> str:
    key = coalesce_key(repository, workflow)
    if not INCIDENT_ID_PATTERN.fullmatch(key):
        raise IncidentStoreError("coalesce key is invalid")
    # A distinct prefix keeps this marker from ever matching the per-run
    # `:v1:<id>` form, because the issue search is a substring test.
    return f"<!-- agentops-watchdog-incident:v1-coalesce:{key} -->"


def diagnosis_comment(record: dict[str, Any]) -> str:
    diagnosis = record.get("diagnosis")
    if not isinstance(diagnosis, dict):
        raise IncidentStoreError("incident diagnosis is missing")
    evidence = diagnosis.get("evidence") if isinstance(diagnosis.get("evidence"), list) else []
    operator_steps = (
        diagnosis.get("operator_steps")
        if isinstance(diagnosis.get("operator_steps"), list)
        else []
    )
    confidence = diagnosis.get("confidence")
    confidence_text = f"{float(confidence):.0%}" if isinstance(confidence, (int, float)) else "unknown"
    lines = [
        "## automated diagnostics 自动诊断",
        "",
        f"- Run: `{markdown_text(record.get('run_url') or record.get('run_id'), maximum=500)}`",
        f"- 分类：`{markdown_text(diagnosis.get('classification'), maximum=80)}`",
        f"- 建议动作：`{markdown_text(diagnosis.get('recommended_action'), maximum=80)}`",
        f"- 置信度：`{confidence_text}`",
        f"- 摘要：{markdown_text(diagnosis.get('summary'), maximum=1600)}",
    ]
    if evidence:
        lines.extend(["", "证据："])
        lines.extend(f"- {markdown_text(item, maximum=600)}" for item in evidence[:8])
    if operator_steps:
        lines.extend(["", "建议检查："])
        lines.extend(f"- {markdown_text(item, maximum=600)}" for item in operator_steps[:8])
    lines.extend(
        [
            "",
            "> 该诊断只提供证据和建议，不会授权重跑、修改代码、读取 Secret 或自动合并。",
        ]
    )
    return "\n".join(lines)


def manual_comment(record: dict[str, Any]) -> str:
    error = markdown_text(record.get("last_diagnosis_error"), maximum=1200)
    reason = (
        "上次诊断已中断，已停止自动重试。"
        if record.get("last_diagnosis_error") == "diagnosis_interrupted"
        else "已达到有限重试上限。"
    )
    return (
        "## automated diagnostics 自动诊断未完成\n\n"
        f"{reason}最后错误：`{error or 'unknown'}`\n\n"
        "请人工检查 automated diagnostics 登录、watchdog host 资源和该 Workflow 的失败证据。"
    )


class IncidentStore:
    def __init__(self, root: Path) -> None:
        self.root = root
        self.lock_path = root / ".incidents.lock"

    def _ensure_root(self) -> None:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        try:
            self.root.chmod(0o700)
        except OSError:
            pass

    @contextmanager
    def _lock(self) -> Iterator[None]:
        self._ensure_root()
        with self.lock_path.open("a+", encoding="utf-8") as handle:
            os.chmod(self.lock_path, 0o600)
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            yield

    def _path(self, incident_id: str) -> Path:
        if not INCIDENT_ID_PATTERN.fullmatch(incident_id):
            raise IncidentStoreError("incident id is invalid")
        return self.root / f"{incident_id}.json"

    def _read_unlocked(self, incident_id: str) -> dict[str, Any]:
        path = self._path(incident_id)
        try:
            record = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError) as exc:
            raise IncidentStoreError(f"cannot load incident {incident_id}: {exc}") from exc
        if not isinstance(record, dict) or record.get("version") != 1:
            raise IncidentStoreError(f"incident {incident_id} has an unsupported format")
        return record

    def _write_unlocked(self, record: dict[str, Any]) -> None:
        incident_id = str(record.get("incident_id") or "")
        write_json_atomic(self._path(incident_id), record)

    def enqueue(self, record: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        incident_id = str(record.get("incident_id") or "")
        with self._lock():
            path = self._path(incident_id)
            if path.exists():
                existing = self._read_unlocked(incident_id)
                existing["last_observed_at"] = record.get("last_observed_at")
                if record.get("error"):
                    existing["error"] = record["error"]
                self._write_unlocked(existing)
                return existing, False
            self._write_unlocked(record)
            return record, True

    def list_records(self, *, read_only: bool = False) -> list[dict[str, Any]]:
        if not self.root.exists():
            return []
        # Atomic record replacement allows dry-run reads without creating locks.
        with nullcontext() if read_only else self._lock():
            records: list[dict[str, Any]] = []
            for path in sorted(self.root.glob("*.json")):
                try:
                    records.append(self._read_unlocked(path.stem))
                except IncidentStoreError:
                    continue
            return records

    def get(self, incident_id: str) -> dict[str, Any]:
        with self._lock():
            return self._read_unlocked(incident_id)

    def update(
        self,
        incident_id: str,
        changes: dict[str, Any],
        *,
        allowed_statuses: set[str] | frozenset[str] | None = None,
    ) -> tuple[dict[str, Any], bool]:
        with self._lock():
            record = self._read_unlocked(incident_id)
            if allowed_statuses is not None and record.get("status") not in allowed_statuses:
                return record, False
            record.update(changes)
            self._write_unlocked(record)
            return record, True

    def claim_next(
        self, *, now: datetime, max_attempts: int,
        processing_timeout: timedelta | None = None,
    ) -> dict[str, Any] | None:
        with self._lock():
            for path in sorted(self.root.glob("*.json")):
                try:
                    record = self._read_unlocked(path.stem)
                except IncidentStoreError:
                    continue
                if record.get("status") == STATUS_PROCESSING and processing_timeout is not None:
                    try:
                        started = datetime.fromisoformat(str(record.get("diagnosis_started_at")))
                        if started.tzinfo is None:
                            raise ValueError("missing timezone")
                        expired = now.astimezone(UTC) - started.astimezone(UTC) >= processing_timeout
                    except ValueError:
                        expired = True
                    if expired:
                        record.update({
                            "status": STATUS_MANUAL,
                            "last_diagnosis_error": "diagnosis_interrupted",
                            "diagnosis_finished_at": now.astimezone(UTC).isoformat(),
                        })
                        self._write_unlocked(record)
                    continue
                if record.get("status") not in CLAIMABLE_STATUSES:
                    continue
                attempts = int(record.get("attempts", 0))
                if attempts >= max_attempts:
                    record["status"] = STATUS_MANUAL
                    self._write_unlocked(record)
                    continue
                next_attempt_at = str(record.get("next_attempt_at") or "")
                if next_attempt_at:
                    try:
                        due = datetime.fromisoformat(next_attempt_at.replace("Z", "+00:00"))
                    except ValueError:
                        due = now
                    if due.astimezone(UTC) > now.astimezone(UTC):
                        continue
                record.update(
                    {
                        "status": STATUS_PROCESSING,
                        "attempts": attempts + 1,
                        "diagnosis_started_at": now.astimezone(UTC).isoformat(),
                    }
                )
                record.pop("next_attempt_at", None)
                self._write_unlocked(record)
                return record
        return None
