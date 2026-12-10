# Scheduled workflow watchdog

Scheduled workflow reliability watchdog. It watches
scheduled GitHub Actions runs in explicitly listed repositories and makes at most
one retry when an infrastructure failure prevented the scheduled run from starting.

## What it does

- Scans configured workflows once per invocation (timer runs every 15 minutes).
- Reruns a failed scheduled run only when all are true:
  - the workflow is explicitly listed in the config;
  - the run was scheduled and failed on its first attempt;
  - the failure is between `grace_minutes` and `lookback_hours` old;
  - the Jobs API is complete and no step started;
  - a fresh read confirms it is still the latest scheduled run;
  - no successful rerun request was already recorded.
- Opens/deduplicates an incident issue after repeated failures and queues redacted
  run/job metadata for read-only diagnosis.
- Optional recovery policies dispatch a fixed maintenance workflow first, verify
  the exact jobs/steps, then rerun the source only if it is still the latest run.

## Safety boundary

- The tool never reads raw job logs, runner labels, environment variables, or
  repository secrets; incident metadata is redacted.
- It only acts on repositories/workflows explicitly listed in
  `watchdog/conf/workflows.example.json`; unknown workflows are skipped.
- A started business step prevents retry. A second failure or uncertain API
  response escalates to an issue instead of retrying again.
- `recovery-policies.json` ships empty; recovery stays disabled until an operator
  explicitly configures it.

## Configuration

```json
{
  "alert_repository": "Example/Repo",
  "grace_minutes": 15,
  "lookback_hours": 24,
  "api_attempts": 3,
  "alert_after_failures": 3,
  "diagnostics_enabled": true,
  "business_receipt_step": "Confirm business outcome",
  "workflows": [
    {"repository": "Example/Repo", "workflow": "scheduled.yml", "name": "Scheduled example"}
  ]
}
```

`watchdog/conf/workflows.example.json` is a safe starting point. Keep real
repository lists in the private deployment config, not in this public repository.

`--config` and `--recovery-policies` accept explicit paths, so a deployment can
keep its real lists outside the checkout.

## Run

```sh
python3 -m watchdog.watchdog --help
python3 -m watchdog.watchdog --dry-run
./bin/agentops-watchdog --dry-run
```

## Tests

```sh
python3 -m unittest discover -s watchdog/tests -v
```

## Deployment

Deployment units live in the private deployment repository, not here. Keep state under
a protected local directory and pass the deployment config explicitly; do not commit
real repository names, hostnames, or tokens.
