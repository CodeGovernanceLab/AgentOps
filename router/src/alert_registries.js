// Fail-safe workflow alert registries for AgentOps Router.
//
// Policy:
// 1. TRADING_PATH_WORKFLOWS (explicit repo + workflow file): alert on 1st failure.
// 2. IMMEDIATE_SCHEDULE_WORKFLOWS (explicit low-frequency schedules): alert on 1st
//    scheduled failure so multi-day cadences do not wait days for a second failure.
// 3. IGNORED_WORKFLOW_REGISTRY + GLOBAL_IGNORED_WORKFLOW_FILES (explicit with reasons):
//    never page Telegram (research, observation, docs, CI, audit, digest, report, autofix).
// 4. Fail-safe default for `schedule` on the default branch: EVERY scheduled workflow NOT
//    explicitly ignored alerts on the first failure if new or over 36 hours apart, otherwise
//    after 2 consecutive failures, with per-signal UTC-day dedupe and 1 recovery notice.
// 5. Non-schedule (`push` / `workflow_dispatch` / `repository_dispatch`) on default branch:
//    alerts only for explicit trading-path or production deploy/runtime workflow files.

export function normalizeWorkflowFile(workflowPath = "") {
  const raw = String(workflowPath || "").trim().replace(/\\/g, "/");
  if (!raw) return "";
  const stripped = raw.replace(/^\.?\/?\.github\/workflows\//i, "");
  const parts = stripped.split("/").filter(Boolean);
  return (parts.length ? parts[parts.length - 1] : stripped).toLowerCase();
}

export function workflowRegistryKey(repo = "", workflowPath = "") {
  const r = String(repo || "").trim().toLowerCase();
  const f = normalizeWorkflowFile(workflowPath);
  if (!r || !f) return "";
  return `${r}:${f}`;
}

function buildRegistryMap(entries) {
  const map = new Map();
  for (const entry of entries) {
    const key = workflowRegistryKey(entry.repo, entry.file);
    if (!key) throw new Error(`Invalid registry entry: ${JSON.stringify(entry)}`);
    if (map.has(key)) throw new Error(`Duplicate registry entry: ${key}`);
    map.set(key, Object.freeze({ ...entry, key }));
  }
  return map;
}

// Explicit trading-path workflows (threshold = 1 failure). Never a name regex.
export const TRADING_PATH_WORKFLOW_ENTRIES = Object.freeze([
  {
    repo: "QuantStrategyLab/CharlesSchwabPlatform",
    file: "execution-report-heartbeat.yml",
    reason: "Schwab live execution report heartbeat",
  },
  {
    repo: "QuantStrategyLab/FirstradePlatform",
    file: "execution-report-heartbeat.yml",
    reason: "Firstrade live execution report heartbeat",
  },
  {
    repo: "QuantStrategyLab/InteractiveBrokersPlatform",
    file: "execution-report-heartbeat.yml",
    reason: "IBKR live execution report heartbeat",
  },
  {
    repo: "QuantStrategyLab/LongBridgePlatform",
    file: "execution-report-heartbeat.yml",
    reason: "LongBridge live execution report heartbeat",
  },
  {
    repo: "QuantStrategyLab/ShadowResearch",
    file: "v2-s4-deploy.yml",
    reason: "V2-S4 shadow observation deploy",
  },
  {
    repo: "QuantStrategyLab/ShadowResearch",
    file: "v2-s4-genesis.yml",
    reason: "V2-S4 shadow observation genesis",
  },
]);

export const TRADING_PATH_WORKFLOWS = buildRegistryMap(TRADING_PATH_WORKFLOW_ENTRIES);

// Explicit low-frequency scheduled workflows (threshold = 1 failure on `schedule` only).
export const IMMEDIATE_SCHEDULE_WORKFLOW_ENTRIES = Object.freeze([
  {
    repo: "PigbibiGovOps/12345HotlineBots",
    file: "guangdong-event.yml",
    reason: "Mon/Wed/Fri recruitment event queue where threshold=2 delays alerts by 2-3 days",
  },
  {
    repo: "CodeGovernanceLab/AgentOps",
    file: "builder-autofix.yml",
    reason: "dispatched runs succeed between polls and would hide an outage of the fix loop",
  },
]);

export const IMMEDIATE_SCHEDULE_WORKFLOWS = buildRegistryMap(IMMEDIATE_SCHEDULE_WORKFLOW_ENTRIES);

// Explicit timer-managed workflows (started via workflow_dispatch by a bot, may have no `schedule` history).
// Private repositories managed by timers can also be configured via the router `TIMER_WORKFLOWS` env var.
export const TIMER_MANAGED_WORKFLOW_ENTRIES = Object.freeze([
  {
    repo: "CodeGovernanceLab/AgentOps",
    file: "builder-autofix.yml",
    reason: "autofix worker may be started by timers without schedule run history",
  },
  {
    repo: "PigbibiGovOps/12345HotlineBots",
    file: "guangdong-event.yml",
    reason: "timer-managed recruitment event workflow",
  },
]);

export const TIMER_MANAGED_WORKFLOWS = buildRegistryMap(TIMER_MANAGED_WORKFLOW_ENTRIES);

// Standard governance, CI, and security scan filenames ignored across all repositories.
export const GLOBAL_IGNORED_WORKFLOW_FILES = new Map([
  ["risk-gate.yml", "PR governance risk gate"],
  ["weekly-gitleaks.yml", "weekly secret scan audit"],
  ["weekly-secret-scan.yml", "weekly secret scan audit"],
  ["codeql.yml", "static analysis CI"],
  ["ci.yml", "repository CI checks"],
  ["docs.yml", "documentation check"],
  ["docs-check.yml", "documentation check"],
  ["live-readonly-verify.yml", "on-demand read-only UI verification"],
  ["live-ui-audit.yml", "on-demand read-only UI audit"],
]);

// Explicit per-repo IGNORE registry (each entry carries an auditable reason).
export const IGNORED_WORKFLOW_ENTRIES = Object.freeze([
  // CodeGovernanceLab
  { repo: "CodeGovernanceLab/AgentOps", file: "daily-digest.yml", reason: "daily exception digest report" },
  { repo: "CodeGovernanceLab/AgentOps", file: "entropy-sweep.yml", reason: "weekly structural entropy audit" },
  { repo: "CodeGovernanceLab/AgentOps", file: "governance-pin-audit.yml", reason: "governance pin audit" },
  { repo: "CodeGovernanceLab/AgentOps", file: "monthly-audit.yml", reason: "monthly multi-model audit report" },
  { repo: "CodeGovernanceLab/AgentOps", file: "weekly-report.yml", reason: "weekly merge report" },
  { repo: "CodeGovernanceLab/AgentOpsRecords", file: "autoland-overrides-ci.yml", reason: "overrides CI check" },
  { repo: "CodeGovernanceLab/AgentOpsRecords", file: "broker-policy-ci.yml", reason: "broker policy CI check" },
  { repo: "CodeGovernanceLab/PrGovernance", file: "weekly-org-audit.yml", reason: "weekly org drift audit" },

  // QuantStrategyLab docs, research, observation, audit, CI, and manual diagnostic workflows
  { repo: "QuantStrategyLab/.github", file: "cross-repo-links.yml", reason: "cross-repo docs link check" },
  { repo: "QuantStrategyLab/FirstradePlatform", file: "fee-schedule-check.yml", reason: "periodic fee schedule audit" },
  { repo: "QuantStrategyLab/HkEquitySnapshotPipelines", file: "monthly_snapshot_audit.yml", reason: "monthly snapshot audit" },
  { repo: "QuantStrategyLab/HkEquityStrategies", file: "drift-check.yml", reason: "strategy research drift audit" },
  { repo: "QuantStrategyLab/HkEquityStrategies", file: "thesis-check.yml", reason: "strategy research thesis audit" },
  { repo: "QuantStrategyLab/InteractiveBrokersPlatform", file: "inspect-historical-execution.yml", reason: "workflow_dispatch historical diagnostic" },
  { repo: "QuantStrategyLab/InteractiveBrokersPlatform", file: "probe-live-permission.yml", reason: "workflow_dispatch permission probe" },
  { repo: "QuantStrategyLab/InteractiveBrokersPlatform", file: "secret-inventory.yml", reason: "secret metadata audit" },
  { repo: "QuantStrategyLab/QuantAdvisorResearch", file: "cross_repo_smoke.yml", reason: "advisory research smoke CI" },
  { repo: "QuantStrategyLab/QuantAdvisorResearch", file: "monthly_advisory_review.yml", reason: "monthly research advisory report" },
  { repo: "QuantStrategyLab/QuantAdvisorResearch", file: "weekly_advisory_review.yml", reason: "weekly research advisory report" },
  { repo: "QuantStrategyLab/QuantPlatformKit", file: "mutation-test.yml", reason: "nightly mutation test CI" },
  { repo: "QuantStrategyLab/QuantPlatformKit", file: "open-downstream-qpk-pin-prs.yml", reason: "automated pin PR maintenance" },
  { repo: "QuantStrategyLab/QuantRuntimeSettings", file: "producer-receiver-contract.yml", reason: "offline contract CI check" },
  { repo: "QuantStrategyLab/QuantRuntimeSettings", file: "publish-m0-research-ledger.yml", reason: "M0 research ledger observation" },
  { repo: "QuantStrategyLab/QuantRuntimeSettings", file: "runtime-artifact-evidence-gate.yml", reason: "runtime artifact evidence audit" },
  { repo: "QuantStrategyLab/UsEquitySnapshotPipelines", file: "portfolio-candidate-readiness.yml", reason: "research candidate readiness audit" },
  { repo: "QuantStrategyLab/UsEquitySnapshotPipelines", file: "run-russell-live-ledger.yml", reason: "manual shadow research ledger (not live trading)" },
  { repo: "QuantStrategyLab/UsEquitySnapshotPipelines", file: "soxl-p1-p3-daily-research.yml", reason: "SOXL daily research pipeline" },
  { repo: "QuantStrategyLab/UsEquitySnapshotPipelines", file: "soxl-v7-nonlive-forward-observation.yml", reason: "SOXL V7 non-live forward observation" },
  { repo: "QuantStrategyLab/UsEquitySnapshotPipelines", file: "tqqq-p1-p3-daily-research.yml", reason: "TQQQ daily research pipeline" },
  { repo: "QuantStrategyLab/UsEquitySnapshotPipelines", file: "tqqq-p3-replay-recovery.yml", reason: "TQQQ research replay recovery" },
  { repo: "QuantStrategyLab/UsEquitySnapshotPipelines", file: "tqqq-v9-free-ohlcv-assurance-calibration.yml", reason: "TQQQ research calibration" },
  { repo: "QuantStrategyLab/UsEquityStrategies", file: "drift-check.yml", reason: "strategy research drift audit" },
  { repo: "QuantStrategyLab/UsEquityStrategies", file: "thesis-check.yml", reason: "strategy research thesis audit" },
]);

export const IGNORED_WORKFLOW_REGISTRY = buildRegistryMap(IGNORED_WORKFLOW_ENTRIES);

// Explicit production deploy/core-runtime workflow files monitored on non-schedule
// default-branch events (push / workflow_dispatch / repository_dispatch), threshold = 2.
export const PRODUCTION_NON_SCHEDULE_WORKFLOW_FILES = new Set([
  "autoland.yml",
  "autoland-health.yml",
  "router-deploy.yml",
  "broker-deploy.yml",
  "broker-policy-deploy.yml",
  "deploy.yml",
  "deploy-on-merge.yml",
  "deploy-pages-on-merge.yml",
  "deploy-worker-on-merge.yml",
  "deploy-macmini.yml",
  "deploy-vps.yml",
  "deploy-strategy-switch-console.yml",
  "cloudflare-deploy.yml",
  "cloudflare-pages-deploy.yml",
  "cloudflare-task-service-deploy.yml",
  "sync-cloud-run-env.yml",
  "release-cloud-run.yml",
  "release-cloudflare-worker.yml",
  "release-digest-candidate.yml",
  "release-flex-job.yml",
  "release-paper-observation.yml",
  "console-full-bundle-release.yml",
  "console-qrs-backend-candidate-release.yml",
  "pages.yml",
]);

export function lookupTradingPathWorkflow(repo = "", workflowPath = "") {
  const key = workflowRegistryKey(repo, workflowPath);
  return key ? TRADING_PATH_WORKFLOWS.get(key) || null : null;
}

export function lookupImmediateScheduleWorkflow(repo = "", workflowPath = "") {
  const key = workflowRegistryKey(repo, workflowPath);
  return key ? IMMEDIATE_SCHEDULE_WORKFLOWS.get(key) || null : null;
}

export function lookupTimerManagedWorkflow(repo = "", workflowPath = "") {
  const key = workflowRegistryKey(repo, workflowPath);
  return key ? TIMER_MANAGED_WORKFLOWS.get(key) || null : null;
}

export function lookupIgnoredWorkflow(repo = "", workflowPath = "") {
  const key = workflowRegistryKey(repo, workflowPath);
  if (key && IGNORED_WORKFLOW_REGISTRY.has(key)) {
    return IGNORED_WORKFLOW_REGISTRY.get(key);
  }
  const file = normalizeWorkflowFile(workflowPath);
  if (file && GLOBAL_IGNORED_WORKFLOW_FILES.has(file)) {
    return { repo: "*", file, reason: GLOBAL_IGNORED_WORKFLOW_FILES.get(file), key: `*:${file}` };
  }
  return null;
}
