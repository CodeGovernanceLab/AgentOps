import test from "node:test";
import assert from "node:assert/strict";
import {
  IGNORED_WORKFLOW_ENTRIES,
  IMMEDIATE_SCHEDULE_WORKFLOW_ENTRIES,
  TRADING_PATH_WORKFLOW_ENTRIES,
  lookupIgnoredWorkflow,
  lookupImmediateScheduleWorkflow,
  lookupTradingPathWorkflow,
} from "../src/alert_registries.js";
import {
  evaluateRuntimeWorkflowSignal,
  isMonitoredRuntimeWorkflow,
  isTradingPathWorkflow,
  shouldAlertWorkflowRun,
} from "../src/index.js";

test("TRADING_PATH_WORKFLOWS is an explicit 6-entry registry (no regex, excludes workflow_dispatch diagnostics)", () => {
  assert.equal(TRADING_PATH_WORKFLOW_ENTRIES.length, 6);
  for (const [repo, file, event] of [
    ["QuantStrategyLab/CharlesSchwabPlatform", "execution-report-heartbeat.yml", "schedule"],
    ["QuantStrategyLab/FirstradePlatform", "execution-report-heartbeat.yml", "schedule"],
    ["QuantStrategyLab/InteractiveBrokersPlatform", "execution-report-heartbeat.yml", "schedule"],
    ["QuantStrategyLab/LongBridgePlatform", "execution-report-heartbeat.yml", "schedule"],
    ["QuantStrategyLab/ShadowResearch", "v2-s4-deploy.yml", "workflow_dispatch"],
    ["QuantStrategyLab/ShadowResearch", "v2-s4-genesis.yml", "workflow_dispatch"],
  ]) {
    const path = `.github/workflows/${file}`;
    assert.equal(isTradingPathWorkflow(repo, path), true, `expected trading-path for ${repo}:${file}`);
    assert.equal(
      shouldAlertWorkflowRun({ name: "Any Title", path, conclusion: "failure", event, head_branch: "main" }, "", "main", repo),
      true,
      `expected alert eligibility for ${repo}:${file}`,
    );
    const dec = evaluateRuntimeWorkflowSignal(
      [{ id: 0, event: "schedule", conclusion: "success", updated_at: "2026-12-13T10:00:00Z" }],
      { id: 1, name: "Any Title", path, conclusion: "failure", event, updated_at: "2026-12-14T18:00:00Z" },
      { repo },
    );
    assert.equal(dec.action, "alert", `trading-path ${repo}:${file} must alert on 1st failure`);
    assert.equal(dec.threshold, 1);
  }

  // Diagnostic workflow_dispatch-only jobs must NOT be treated as trading-path even if name contains "Execution".
  assert.equal(
    isTradingPathWorkflow("QuantStrategyLab/InteractiveBrokersPlatform", ".github/workflows/inspect-historical-execution.yml"),
    false,
  );
  assert.equal(
    shouldAlertWorkflowRun(
      {
        name: "Inspect Historical IBKR Execution",
        path: ".github/workflows/inspect-historical-execution.yml",
        conclusion: "failure",
        event: "workflow_dispatch",
        head_branch: "main",
      },
      "",
      "main",
      "QuantStrategyLab/InteractiveBrokersPlatform",
    ),
    false,
  );
});

test("fail-safe schedule selection covers all required production and business schedules at daily cadence", () => {
  const requiredCovered = [
    ["QuantStrategyLab/SchwabTokenAutoRefresher", "main.yml", "Schwab Token Auto Refresher"],
    ["Pigbibi/PhotoCull", "cloudflare-token-health.yml", "Cloudflare API Token Health Check"],
    ["PigbibiGovOps/MedicalClaimAssistant", "cloudflare-token-health.yml", "Cloudflare API Token Health Check"],
    ["PigbibiGovOps/PersonalAIService", "cloudflare-token-health.yml", "Cloudflare API Token Health Check"],
    ["QuantStrategyLab/QuantPlatformKit", "qpk-github-app-health.yml", "QPK GitHub App Health"],
    ["QuantStrategyLab/UsEquitySnapshotPipelines", "snapshot-artifact-health.yml", "Snapshot Artifact Health"],
    ["QuantStrategyLab/HkEquitySnapshotPipelines", "hk-snapshot-artifact-health.yml", "HK Snapshot Artifact Health"],
    ["QuantStrategyLab/UsEquitySnapshotPipelines", "update-source-input-data.yml", "Update Source Input Data"],
    ["QuantStrategyLab/CharlesSchwabPlatform", "account-facts-sync.yml", "Schwab Account Facts Sync"],
    ["QuantStrategyLab/CharlesSchwabPlatform", "digest-candidates-daily.yml", "Digest Candidates Daily"],
    ["QuantStrategyLab/InteractiveBrokersPlatform", "digest-candidates-daily.yml", "Digest Candidates Daily"],
    ["PigbibiGovOps/12345HotlineBots", "schedule-liveness.yml", "Schedule liveness"],
    ["PigbibiGovOps/LegalAdvisorAssistant", "external-macmini-watchdog.yml", "External mac-mini Watchdog"],
    ["PigbibiGovOps/LegalAdvisorAssistant", "gateway-watchdog.yml", "Legal Advisor Bot Watchdog"],
    ["PigbibiGovOps/TravelComplianceWatch", "monthly-watchdog.yml", "monthly-ctrip-compliance-watchdog"],
    ["Pigbibi/PushPlusSmsToTelegram", "delivery-monitor.yml", "Monitor SMS delivery path"],
    ["QuantStrategyLab/UsEquitySnapshotPipelines", "daily-research-schedule-watchdog.yml", "Daily Research Schedule Watchdog"],
    ["Pigbibi/GoogleVoicePulseBot", "main.yml", "Google Voice Keep Alive & Auto Log"],
    ["Pigbibi/TelecomMonthlyClaim", "monthly-claim.yml", "Monthly Beijing Telecom Claim"],
    ["PigbibiGovOps/12345HotlineBots", "guangdong-main.yml", "广东 - 主体分类统一举报"],
    ["PigbibiGovOps/12345HotlineBots", "guangzhou-main.yml", "广州 - 12345 自动化举报任务"],
    ["PigbibiGovOps/MedicalClaimAssistant", "outpatient-claim-submit.yml", "outpatient-claim-submit"],
    ["PigbibiGovOps/RecordingArchiveAssistant", "archive-recordings.yml", "Archive Xiaomi recordings"],
    ["QuantStrategyLab/QuantInternalOps", "ops-free-tier-guard.yml", "GCP Always-Free Tier Guard"],
  ];

  for (const [repo, file, name] of requiredCovered) {
    const path = `.github/workflows/${file}`;
    assert.equal(isTradingPathWorkflow(repo, path), false, `${repo}:${file} should use threshold 2, not trading-path 1`);
    assert.equal(
      shouldAlertWorkflowRun({ name, path, conclusion: "failure", event: "schedule", head_branch: "main" }, "", "main", repo),
      true,
      `expected fail-safe schedule coverage for ${repo}:${file}`,
    );
    const previous = { id: 0, event: "schedule", conclusion: "success", updated_at: "2026-12-13T10:00:00Z" };
    const first = evaluateRuntimeWorkflowSignal(
      [previous],
      { id: 1, name, path, conclusion: "failure", event: "schedule", updated_at: "2026-12-14T10:00:00Z" },
      { repo },
    );
    assert.equal(first.action, "suppress", `${repo}:${file} must suppress 1st transient failure`);
    assert.equal(first.threshold, 2);
    const second = evaluateRuntimeWorkflowSignal(
      [previous, { id: 1, name, path, conclusion: "failure", event: "schedule", updated_at: "2026-12-14T10:00:00Z" }],
      { id: 2, name, path, conclusion: "failure", event: "schedule", updated_at: "2026-12-14T11:00:00Z" },
      { repo },
    );
    assert.equal(second.action, "alert", `${repo}:${file} must alert on 2nd consecutive failure`);
  }

  // Fail-safe: any brand-new unknown scheduled workflow on default branch is monitored unless ignored.
  assert.equal(
    shouldAlertWorkflowRun(
      {
        name: "Brand New Unregistered Cron",
        path: ".github/workflows/brand-new-job.yml",
        conclusion: "failure",
        event: "schedule",
        head_branch: "main",
      },
      "",
      "main",
      "QuantStrategyLab/FutureRepo",
    ),
    true,
  );
});

test("IMMEDIATE_SCHEDULE_WORKFLOWS alerts on 1st scheduled failure without treating workflow_dispatch as trading-path", () => {
  assert.ok(IMMEDIATE_SCHEDULE_WORKFLOW_ENTRIES.length >= 1);
  assert.ok(IMMEDIATE_SCHEDULE_WORKFLOW_ENTRIES.every((e) => typeof e.reason === "string" && e.reason.trim().length >= 5));

  const repo = "PigbibiGovOps/12345HotlineBots";
  const path = ".github/workflows/guangdong-event.yml";
  assert.ok(lookupImmediateScheduleWorkflow(repo, path));
  assert.equal(isTradingPathWorkflow(repo, path), false);
  assert.equal(
    shouldAlertWorkflowRun({ name: "广东 - 招聘事件举报", path, conclusion: "failure", event: "schedule", head_branch: "main" }, "", "main", repo),
    true,
  );
  assert.equal(
    shouldAlertWorkflowRun({ name: "广东 - 招聘事件举报", path, conclusion: "failure", event: "workflow_dispatch", head_branch: "main" }, "", "main", repo),
    false,
  );

  const first = evaluateRuntimeWorkflowSignal(
    [],
    { id: 10, name: "广东 - 招聘事件举报", path, conclusion: "failure", event: "schedule", updated_at: "2026-12-17T03:38:00Z" },
    { repo },
  );
  assert.equal(first.action, "alert");
  assert.equal(first.threshold, 1);
  assert.equal(first.tradingPath, false);

  // Earlier suppressed workflow_dispatch failure on the same UTC day must not consume the scheduled alert.
  const afterManualFailure = evaluateRuntimeWorkflowSignal(
    [{ id: 9, name: "广东 - 招聘事件举报", path, conclusion: "failure", event: "workflow_dispatch", updated_at: "2026-12-17T01:00:00Z" }],
    { id: 10, name: "广东 - 招聘事件举报", path, conclusion: "failure", event: "schedule", updated_at: "2026-12-17T03:38:00Z" },
    { repo },
  );
  assert.equal(afterManualFailure.action, "alert");
  assert.equal(afterManualFailure.consecutiveFailures, 1);
  assert.equal(afterManualFailure.threshold, 1);

  const recovered = evaluateRuntimeWorkflowSignal(
    [{ id: 10, name: "广东 - 招聘事件举报", path, conclusion: "failure", event: "schedule", updated_at: "2026-12-17T03:38:00Z" }],
    { id: 11, name: "广东 - 招聘事件举报", path, conclusion: "success", event: "schedule", updated_at: "2026-12-18T09:40:00Z" },
    { repo },
  );
  assert.equal(recovered.action, "recover");
  assert.equal(recovered.threshold, 1);
});

test("IGNORED_WORKFLOW_REGISTRY suppresses research, observation, audit, docs, CI, and Run Russell Live Ledger with reasons", () => {
  assert.ok(IGNORED_WORKFLOW_ENTRIES.every((e) => typeof e.reason === "string" && e.reason.trim().length >= 5));
  for (const [repo, file, event] of [
    ["QuantStrategyLab/UsEquitySnapshotPipelines", "run-russell-live-ledger.yml", "workflow_dispatch"],
    ["QuantStrategyLab/UsEquitySnapshotPipelines", "soxl-v7-nonlive-forward-observation.yml", "schedule"],
    ["QuantStrategyLab/UsEquitySnapshotPipelines", "tqqq-p1-p3-daily-research.yml", "schedule"],
    ["QuantStrategyLab/QuantAIService", "q04-shadow.yml", "schedule"],
    ["QuantStrategyLab/QuantAIService", "monthly-orchestrator.yml", "schedule"],
    ["QuantStrategyLab/QuantRuntimeSettings", "publish-m0-research-ledger.yml", "schedule"],
    ["QuantStrategyLab/QuantPlatformKit", "mutation-test.yml", "schedule"],
    ["CodeGovernanceLab/AgentOps", "daily-digest.yml", "schedule"],
    ["CodeGovernanceLab/AgentOps", "weekly-report.yml", "schedule"],
    ["QuantStrategyLab/InteractiveBrokersPlatform", "risk-gate.yml", "schedule"],
    ["QuantStrategyLab/CharlesSchwabPlatform", "weekly-gitleaks.yml", "schedule"],
  ]) {
    const path = `.github/workflows/${file}`;
    assert.ok(lookupIgnoredWorkflow(repo, path), `expected ignore registry entry for ${repo}:${file}`);
    assert.equal(lookupTradingPathWorkflow(repo, path), null);
    assert.equal(
      isMonitoredRuntimeWorkflow({ name: "Any", path, conclusion: "failure", event, head_branch: "main" }, "", "main", repo),
      false,
      `expected ${repo}:${file} to be ignored`,
    );
  }
});

test("first, weekly and monthly failures alert immediately, daily and 36h need two", () => {
  const failure = { id: 2, event: "schedule", conclusion: "failure", created_at: "2027-02-01T12:00:00Z" };
  const manual = { ...failure, id: 3, event: "workflow_dispatch", created_at: "2027-02-01T11:59:00Z" };
  for (const hours of [0, 24, 36, 37, 168, 744]) {
    const previous = { id: 1, event: "schedule", conclusion: "success",
      created_at: new Date(Date.parse(failure.created_at) - hours * 3600000).toISOString() };
    const history = hours ? [previous, manual] : [manual];
    const immediate = !hours || hours > 36;
    assert.equal(evaluateRuntimeWorkflowSignal(history, failure).action, immediate ? "alert" : "suppress");
    const next = { ...failure, id: 4, created_at: "2027-02-01T13:00:00Z" };
    assert.equal(evaluateRuntimeWorkflowSignal([failure, ...history], next).action, immediate ? "suppress" : "alert");
    assert.equal(evaluateRuntimeWorkflowSignal([failure, ...history], { ...next, conclusion: "success" }).action,
      immediate ? "recover" : "suppress");
  }
});
