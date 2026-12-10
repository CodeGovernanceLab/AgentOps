from __future__ import annotations

from datetime import UTC, datetime
from typing import Any, Callable, Protocol

from .github import GitHubError
from .incidents import (
    STATUS_DIAGNOSED,
    STATUS_MANUAL,
    STATUS_RECOVERED,
    IncidentStore,
    IncidentStoreError,
    build_incident,
    coalesce_marker,
    diagnosis_comment,
    manual_comment,
)
from .redaction import markdown_text, redact_text


class IncidentTarget(Protocol):
    repository: str
    workflow: str
    name: str
    requires_business_receipt: bool


class IncidentClient(Protocol):
    def has_business_receipt(self, repository: str, run_id: int, attempt: int, step_name: str = "Confirm business outcome") -> bool: ...

    def ensure_alert_issue(
        self, *, repository: str, marker: str, title: str, body: str
    ) -> tuple[int, bool]: ...

    def close_alert_issue(self, repository: str, issue_number: int, message: str) -> None: ...

    def comment_issue(self, repository: str, issue_number: int, message: str) -> None: ...


Emit = Callable[..., None]


class IncidentManager:
    """Own incident lifecycle while the reliability controller retains policy."""

    def __init__(
        self,
        *,
        store: IncidentStore,
        client: IncidentClient,
        alert_repository: str,
        dry_run: bool,
        emit: Emit,
        now: Callable[[], datetime],
        business_receipt_step: str = "Confirm business outcome",
    ) -> None:
        self.store = store
        self.client = client
        self.alert_repository = alert_repository
        self.dry_run = dry_run
        self.emit = emit
        self.now = now
        self.business_receipt_step = business_receipt_step

    def record(
        self,
        target: IncidentTarget,
        run: dict[str, Any],
        jobs: dict[str, Any],
        *,
        kind: str,
        error: object = "",
        issue_number: int | None = None,
    ) -> None:
        raw_run_id = run.get("id")
        if not isinstance(raw_run_id, int) or isinstance(raw_run_id, bool):
            self.emit("incident_record_failed", kind=kind, error="run id is missing or invalid")
            return
        run_id = raw_run_id
        if self.dry_run:
            self.emit(
                "incident_would_open",
                repository=target.repository,
                workflow=target.workflow,
                run_id=run_id,
                kind=kind,
            )
            return
        try:
            proposed = build_incident(
                repository=target.repository,
                workflow=target.workflow,
                workflow_name=target.name,
                run=run,
                jobs=jobs,
                kind=kind,
                observed_at=self.now(),
                error=error,
            )
            record, created = self.store.enqueue(proposed)
            incident_id = str(record["incident_id"])
            if isinstance(issue_number, int):
                record, _ = self.store.update(incident_id, {"issue_number": issue_number})
            issue_created: bool | None = None
            if not isinstance(record.get("issue_number"), int):
                marker = coalesce_marker(target.repository, target.workflow)
                run_url = markdown_text(record.get("run_url") or run_id, maximum=500)
                body = (
                    "外部巡检确认本次定时任务已经开始执行，或已进入后续尝试，因此不会自动重跑。\n\n"
                    f"- Repository: `{target.repository}`\n"
                    f"- Workflow: `{target.workflow}` ({markdown_text(target.name, maximum=200)})\n"
                    f"- Run: {run_url}\n"
                    f"- Attempt: `{record.get('run_attempt')}`\n"
                    f"- Incident kind: `{markdown_text(kind, maximum=80)}`\n\n"
                    "已排队等待 automated diagnostics 对筛选后的 job/step 元数据做只读诊断。"
                )
                created_issue, issue_created = self.client.ensure_alert_issue(
                    repository=self.alert_repository,
                    marker=marker,
                    title=f"[Actions Reliability] diagnosis: {target.repository}/{target.workflow}",
                    body=body,
                )
                record, _ = self.store.update(incident_id, {"issue_number": created_issue})
                if not issue_created:
                    self._append_repeat_note(record, run_url=run_url, kind=kind)
            self.emit(
                "incident_queued" if created else "incident_deduplicated",
                incident_id=incident_id,
                repository=target.repository,
                workflow=target.workflow,
                run_id=run_id,
                issue_number=record.get("issue_number"),
                issue_created=issue_created,
            )
        except (IncidentStoreError, OSError, RuntimeError) as exc:
            self.emit(
                "incident_record_failed",
                repository=target.repository,
                workflow=target.workflow,
                run_id=run_id,
                error=redact_text(exc, maximum=800),
            )

    def _append_repeat_note(self, record: dict[str, Any], *, run_url: str, kind: str) -> None:
        """Report a repeat failure on the issue the outage already has."""

        issue_number = record.get("issue_number")
        if not isinstance(issue_number, int):
            return
        incident_id = str(record.get("incident_id") or "")
        comment = (
            "同一 Workflow 的同类失败再次出现，合并到本 Issue，不再新建。\n\n"
            f"- Run: {run_url}\n"
            f"- Attempt: `{record.get('run_attempt')}`\n"
            f"- Incident kind: `{markdown_text(kind, maximum=80)}`\n"
            f"- Observed at: `{record.get('observed_at')}`"
        )
        try:
            self.client.comment_issue(self.alert_repository, issue_number, comment)
            self.store.update(incident_id, {"repeat_notice_published_at": self.now().isoformat()})
        except (IncidentStoreError, RuntimeError) as exc:
            self.emit(
                "repeat_notice_failed",
                incident_id=incident_id,
                error=redact_text(exc, maximum=800),
            )
            return
        self.emit("repeat_notice_published", incident_id=incident_id, issue_number=issue_number)

    @staticmethod
    def _parse_time(value: object) -> datetime:
        if not isinstance(value, str):
            raise ValueError("timestamp is missing")
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None:
            raise ValueError("timestamp has no timezone")
        return parsed.astimezone(UTC)

    @classmethod
    def is_recovery_run(cls, record: dict[str, Any], latest_run: dict[str, Any]) -> bool:
        if latest_run.get("status") != "completed" or latest_run.get("conclusion") != "success":
            return False
        latest_id = latest_run.get("id")
        incident_run_id = record.get("run_id")
        latest_attempt = latest_run.get("run_attempt")
        incident_attempt = record.get("run_attempt")
        if latest_id == incident_run_id:
            return (
                isinstance(latest_attempt, int)
                and isinstance(incident_attempt, int)
                and latest_attempt > incident_attempt
            )
        try:
            latest_created = cls._parse_time(latest_run.get("created_at"))
            incident_created = cls._parse_time(record.get("run_created_at"))
        except (TypeError, ValueError):
            return False
        return latest_created > incident_created

    def _confirmed_business_recovery(self, target: IncidentTarget, run: dict[str, Any]) -> bool:
        run_id, attempt = run.get("id"), run.get("run_attempt")
        if run.get("event") != "schedule" or type(run_id) is not int or type(attempt) is not int:
            return False
        try:
            confirmed = self.client.has_business_receipt(target.repository, run_id, attempt, self.business_receipt_step)
        except GitHubError:
            self.emit("business_recovery_receipt_unavailable", repository=target.repository, run_id=run_id)
            return False
        if not confirmed:
            self.emit("business_recovery_receipt_missing", repository=target.repository, run_id=run_id)
        return confirmed

    def reconcile(self, target: IncidentTarget, latest_run: dict[str, Any]) -> None:
        try:
            records = [
                record
                for record in self.store.list_records(read_only=self.dry_run)
                if record.get("repository") == target.repository
                and record.get("workflow") == target.workflow
                and record.get("status") != STATUS_RECOVERED
            ]
        except IncidentStoreError as exc:
            self.emit("incident_reconcile_failed", repository=target.repository, error=str(exc))
            return
        business_recovery = None if target.requires_business_receipt else True
        settled: set[str] = set()
        for record in records:
            incident_id = str(record.get("incident_id") or "")
            if incident_id in settled:
                # An earlier record in this pass already closed the shared issue.
                continue
            issue_number = record.get("issue_number")
            is_recovery = self.is_recovery_run(record, latest_run)
            if is_recovery and business_recovery is None:
                business_recovery = self._confirmed_business_recovery(target, latest_run)
            if is_recovery and business_recovery:
                if self.dry_run:
                    self.emit("incident_recovery_would_close", incident_id=incident_id)
                    continue
                if isinstance(issue_number, int):
                    try:
                        self.client.close_alert_issue(
                            self.alert_repository,
                            issue_number,
                            (
                                "后续定时运行已提供确认业务恢复的回执，自动关闭此诊断 Issue。"
                                if target.requires_business_receipt
                                else "后续定时运行已成功，可靠性控制器确认恢复并自动关闭此诊断 Issue。"
                            ),
                        )
                    except RuntimeError as exc:
                        self.emit("incident_close_failed", incident_id=incident_id, error=str(exc))
                        continue
                try:
                    self.store.update(
                        incident_id,
                        {
                            "status": STATUS_RECOVERED,
                            "recovered_at": self.now().isoformat(),
                            "recovery_run_id": latest_run.get("id"),
                            "recovery_run_attempt": latest_run.get("run_attempt"),
                        },
                    )
                except IncidentStoreError as exc:
                    self.emit("incident_state_update_failed", incident_id=incident_id, error=str(exc))
                    continue
                settled.add(incident_id)
                self.emit("incident_closed", incident_id=incident_id, issue_number=issue_number)
                if isinstance(issue_number, int):
                    self._settle_shared_issue(
                        records,
                        issue_number=issue_number,
                        closed_by=incident_id,
                        latest_run=latest_run,
                        settled=settled,
                    )
                continue
            if self.dry_run or not isinstance(issue_number, int):
                continue
            comment = ""
            published_field = ""
            if record.get("status") == STATUS_DIAGNOSED and not record.get("diagnosis_published_at"):
                try:
                    comment = diagnosis_comment(record)
                except IncidentStoreError as exc:
                    self.emit("diagnosis_render_failed", incident_id=incident_id, error=str(exc))
                    continue
                published_field = "diagnosis_published_at"
            elif record.get("status") == STATUS_MANUAL and not record.get("manual_notice_published_at"):
                comment = manual_comment(record)
                published_field = "manual_notice_published_at"
            if not comment:
                continue
            try:
                self.client.comment_issue(self.alert_repository, issue_number, comment)
                self.store.update(incident_id, {published_field: self.now().isoformat()})
            except (IncidentStoreError, RuntimeError) as exc:
                self.emit("diagnosis_publish_failed", incident_id=incident_id, error=str(exc))
                continue
            self.emit("diagnosis_published", incident_id=incident_id, issue_number=issue_number)

    def _settle_shared_issue(
        self,
        records: list[dict[str, Any]],
        *,
        issue_number: int,
        closed_by: str,
        latest_run: dict[str, Any],
        settled: set[str],
    ) -> None:
        """Mark the other incidents that shared the now-closed issue as recovered.

        Coalescing means several incidents can point at one issue. Without this,
        the next pass would try to close an issue that is already closed and
        post one duplicate close comment per record, and a stale record that was
        later diagnosed would comment on a closed issue.
        """

        for sibling in records:
            sibling_id = str(sibling.get("incident_id") or "")
            if sibling_id == closed_by or sibling_id in settled:
                continue
            if sibling.get("issue_number") != issue_number:
                continue
            try:
                self.store.update(
                    sibling_id,
                    {
                        "status": STATUS_RECOVERED,
                        "recovered_at": self.now().isoformat(),
                        "recovery_run_id": latest_run.get("id"),
                        "recovery_run_attempt": latest_run.get("run_attempt"),
                        "recovered_with_issue_of": closed_by,
                    },
                )
            except IncidentStoreError as exc:
                self.emit(
                    "incident_state_update_failed",
                    incident_id=sibling_id,
                    error=str(exc),
                )
                continue
            settled.add(sibling_id)
            self.emit(
                "incident_closed_with_shared_issue",
                incident_id=sibling_id,
                issue_number=issue_number,
                closed_by=closed_by,
            )
