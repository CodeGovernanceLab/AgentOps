// AgentOps webhook router: turns Coordinator App webhooks into one Autoland run per pull request,
// and dispatches Builder autofix asynchronously when a Builder PR is labelled `agent:needs-fix`.
// It holds no merge logic. It verifies the webhook signature, maps the event to (repo, PR number
// or head sha), and sends repository_dispatch events to the AgentOps repository.

import {
  PRODUCTION_NON_SCHEDULE_WORKFLOW_FILES,
  lookupIgnoredWorkflow,
  lookupTradingPathWorkflow,
  normalizeWorkflowFile,
} from "./alert_registries.js";
import { maybeBatchCard } from "./batch.js";
import { ApprovalBatchStore } from "./batch_store.js";
import {
  buildDecisionCardPayload,
  buildDeployApprovalCardPayload,
  buildDeployInitialKeyboard,
  buildInitialKeyboard,
  evaluatePatExpiries,
  formatPatExpiryReminder,
  formatWorkflowAlert,
  formatWorkflowRecovery,
  handleTelegramWebhook,
  normalizeBotLogin,
  resolveLocale,
  resolveOwnerPat,
  signCallback,
  signDeployCallback,
  verifyCallback,
  verifyDeployCallback,
} from "./telegram.js";

const API = "https://api.github.com";
const TELEGRAM_API = "https://api.telegram.org";
const UA = "agentops-router";
const enc = new TextEncoder();
const NEEDS_FIX_LABEL = "agent:needs-fix";
const OPS_LABEL_RE = /^agentops:(?:run|disable|enable)(?:\/[\w.-]+\.ya?ml)?$/;
const DISPATCH_STATUS_CONTEXTS = new Set(["risk-gate", "ai-review", "clearing-label"]);
const DISPATCH_SUITE_CONCLUSIONS = new Set(["success", "failure", "cancelled", "timed_out"]);
const ALERT_WORKFLOW_CONCLUSIONS = new Set(["failure", "timed_out", "startup_failure"]);
const IGNORED_ALERT_WORKFLOW_EVENTS = new Set([
  "pull_request",
  "pull_request_target",
  "pull_request_review",
  "pull_request_review_comment",
  "merge_group",
  "dynamic",
  "dependabot",
  "workflow_call",
  "check_suite",
  "check_run",
]);
// Fallback name filters used ONLY when a synthetic test payload omits `workflow_run.path`.
// Real GitHub `workflow_run` payloads always carry `path` and use the explicit registries in `./alert_registries.js`.
const LEGACY_IGNORED_WORKFLOW_NAMES = new Set([
  "builder autofix",
  "daily digest",
  "weekly merge report",
  "repository hygiene",
  "pr risk gate",
  "pr review signal",
  "governance pin audit",
  "refresh opencode go models",
]);
const LEGACY_IGNORED_NAME_RE = /\b(ci|test(?:s|ing)?|lint|actionlint|docs?(?:[- ]?(?:check|acceptance|lint))?|dependabot|codeql|analy[sz](?:e|is)|hygiene|autofix|daily[- ]digest|weekly[- ]?(?:merge[- ]?)?report|monthly[- ]audit|pr[- ]risk[- ]gate|pr[- ]review|pin[- ]audit|structural[- ]ratchet|secret[- ]scan|live[- ]?read[- ]?only[- ]?(?:ui[- ]?)?(?:verify|audit)|live[- ]ui[- ]audit)\b/i;
const LEGACY_NON_SCHEDULE_DEPLOY_RE = /\b(deploy(?:ment)?|release|rollback|autoland|router)\b/i;
const DEFAULT_MAX_STALE_MINUTES = 150;
const DEFAULT_ALERT_LOOKBACK_MINUTES = 130;
const HEALTH_CRON = "7,37 * * * *";
const LEGACY_RECONCILE_CRON = "23 */2 * * *";
const cronSignalState = new Map();
const sentDeployApprovalCards = new Map();
const DEPLOY_CARD_DEDUPE_MS = 6 * 3600 * 1000;

export function resetRuntimeAlertState() {
  cronSignalState.clear();
  sentDeployApprovalCards.clear();
}

export function utcDayKey(tsRaw, fallbackMs = Date.now()) {
  const ms = typeof tsRaw === "number" ? tsRaw : Date.parse(String(tsRaw || ""));
  const effective = Number.isFinite(ms) ? ms : fallbackMs;
  return new Date(effective).toISOString().slice(0, 10);
}

export function isTradingPathWorkflow(repo = "", workflowPath = "") {
  return Boolean(lookupTradingPathWorkflow(repo, workflowPath));
}

export function evaluateCronSignal(signalKey, failed, nowMs = Date.now(), threshold = 2) {
  const cur = cronSignalState.get(signalKey) || { failures: 0, alerted: false, lastAlertDay: "" };
  const today = utcDayKey(nowMs, nowMs);
  if (failed) {
    cur.failures += 1;
    if (cur.failures >= threshold && cur.lastAlertDay !== today) {
      cur.alerted = true;
      cur.lastAlertDay = today;
      cronSignalState.set(signalKey, cur);
      return { action: "alert", consecutiveFailures: cur.failures, threshold };
    }
    cronSignalState.set(signalKey, cur);
    return { action: "suppress", consecutiveFailures: cur.failures, threshold };
  }
  const prior = cur.failures;
  const wasAlerted = cur.alerted;
  cronSignalState.set(signalKey, { failures: 0, alerted: false, lastAlertDay: cur.lastAlertDay });
  if (wasAlerted && prior >= threshold) {
    return { action: "recover", priorFailures: prior, threshold };
  }
  return { action: "suppress", priorFailures: 0, threshold };
}

export function hex(buf) {
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export async function verifySignature(secret, body, header) {
  if (!secret || !header || !header.startsWith("sha256=")) return false;
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const expected = "sha256=" + hex(await crypto.subtle.sign("HMAC", key, enc.encode(body)));
  if (expected.length !== header.length) return false;
  let diff = 0;
  for (let i = 0; i < expected.length; i++) diff |= expected.charCodeAt(i) ^ header.charCodeAt(i);
  return diff === 0;
}

// Map a webhook to the pull requests Autoland should evaluate.
const REVIEW_RECEIPT_MARKERS = [
  "<!-- ai-review-receipt:",
  "<!-- codex-review-receipt:",
  "<!-- codex-review-state:",
];

export function targets(event, p, builderLogin, allowedOwners = "", reviewerLogins = "") {
  const repo = p.repository?.full_name;
  if (!repo) return [];
  const owners = allowedOwners.split(/[\s,]+/).filter(Boolean).map((o) => o.toLowerCase());
  // Fail closed: without an allowlist nothing is dispatched.
  if (!owners.includes(repo.split("/")[0].toLowerCase())) return [];
  const authors = String(builderLogin || "").split(/[\s,]+/).filter(Boolean);
  const reviewers = String(reviewerLogins || "").split(/[\s,]+/).filter(Boolean);
  const fromBuilder = (pr) => authors.includes(pr?.user?.login);
  switch (event) {
    case "pull_request":
      if (!["opened", "reopened", "ready_for_review", "labeled", "unlabeled"].includes(p.action)) return [];
      if (p.action === "labeled" && p.label?.name === NEEDS_FIX_LABEL) return [];
      if (p.pull_request?.draft || !fromBuilder(p.pull_request)) return [];
      return [{ repo, ref: String(p.pull_request.number) }];
    case "pull_request_review":
      if (p.action !== "submitted" || !fromBuilder(p.pull_request)) return [];
      return [{ repo, ref: String(p.pull_request.number) }];
    case "issues": {
      if (!["opened", "labeled"].includes(p.action)) return [];
      const issue = p.issue;
      if (!issue || issue.pull_request || issue.number == null) return [];
      if (issue.state && issue.state !== "open") return [];
      if (!fromBuilder(issue)) return [];
      const labels = p.action === "labeled"
        ? [p.label?.name || ""]
        : (issue.labels || []).map((lb) => lb?.name || "");
      if (!labels.some((name) => OPS_LABEL_RE.test(String(name)))) return [];
      return [{ repo, ref: `ops:${issue.number}` }];
    }
    case "issue_comment": {
      if (!["created", "edited"].includes(p.action)) return [];
      if (!p.issue?.pull_request || p.issue?.number == null) return [];
      if (p.issue.state && p.issue.state !== "open") return [];
      if (!fromBuilder(p.issue)) return [];
      if (!reviewers.includes(p.comment?.user?.login)) return [];
      const commentBody = String(p.comment?.body || "");
      if (!REVIEW_RECEIPT_MARKERS.some((marker) => commentBody.includes(marker))) return [];
      return [{ repo, ref: String(p.issue.number) }];
    }
    case "check_suite": {
      const s = p.check_suite;
      if (p.action !== "completed" || !s) return [];
      if (s.conclusion && !DISPATCH_SUITE_CONCLUSIONS.has(s.conclusion)) return [];
      const prs = (s.pull_requests || []).filter((pr) => pr.base?.repo?.full_name === repo || !pr.base?.repo);
      if (prs.length) return prs.map((pr) => ({ repo, ref: String(pr.number) }));
      // Default-branch suites carry no PR (including Autoland's own runs): nothing to land.
      if (!s.head_branch || s.head_branch === p.repository.default_branch) return [];
      return /^[0-9a-f]{40}$/.test(s.head_sha || "") ? [{ repo, ref: s.head_sha }] : [];
    }
    case "status": {
      if (!/^[0-9a-f]{40}$/.test(p.sha || "")) return [];
      const awaitingAgentClear = p.context === "risk-gate"
        && p.state === "failure"
        && /or agent-approved/i.test(String(p.description || ""));
      if (p.state !== "success" && !awaitingAgentClear) return [];
      if (p.context && !DISPATCH_STATUS_CONTEXTS.has(p.context)) return [];
      const branches = (p.branches || []).map((b) => b.name);
      if (branches.length && branches.every((b) => b === p.repository.default_branch)) return [];
      return [{ repo, ref: p.sha }];
    }
    default:
      return [];
  }
}

// Map a `pull_request` labeled `agent:needs-fix` webhook to an immediate Builder autofix dispatch.
export function autofixTargets(event, p, builderLogin, allowedOwners = "") {
  if (event !== "pull_request" || p.action !== "labeled") return [];
  if (p.label?.name !== NEEDS_FIX_LABEL) return [];
  const repo = p.repository?.full_name;
  if (!repo) return [];
  const owners = allowedOwners.split(/[\s,]+/).filter(Boolean).map((o) => o.toLowerCase());
  if (!owners.includes(repo.split("/")[0].toLowerCase())) return [];
  const authors = String(builderLogin || "").split(/[\s,]+/).filter(Boolean);
  const pr = p.pull_request;
  if (!pr || pr.draft || pr.state === "closed" || pr.number == null) return [];
  if (!authors.includes(pr.user?.login)) return [];
  return [{ repo, pr: String(pr.number) }];
}

export function pemToDer(pem) {
  const b64 = pem.replace(/-----[^-]+-----/g, "").replace(/\s+/g, "");
  return Uint8Array.from(atob(b64), (c) => c.charCodeAt(0));
}

function derLength(n) {
  if (n < 0x80) return [n];
  const bytes = [];
  while (n > 0) { bytes.unshift(n & 0xff); n >>= 8; }
  return [0x80 | bytes.length, ...bytes];
}

// GitHub App keys are PKCS#1; WebCrypto imports PKCS#8.
export function pkcs1ToPkcs8(pkcs1) {
  const algo = [0x30, 0x0d, 0x06, 0x09, 0x2a, 0x86, 0x48, 0x86, 0xf7, 0x0d, 0x01, 0x01, 0x01, 0x05, 0x00];
  const octet = [0x04, ...derLength(pkcs1.length), ...pkcs1];
  const body = [0x02, 0x01, 0x00, ...algo, ...octet];
  return Uint8Array.from([0x30, ...derLength(body.length), ...body]);
}

const b64url = (bytes) => btoa(String.fromCharCode(...new Uint8Array(bytes))).replace(/\+/g, "-").replace(/\//g, "_").replace(/=+$/, "");

export async function appJwt(appId, pem, now = Math.floor(Date.now() / 1000)) {
  let der = pemToDer(pem);
  if (pem.includes("BEGIN RSA PRIVATE KEY")) der = pkcs1ToPkcs8(der);
  const key = await crypto.subtle.importKey("pkcs8", der, { name: "RSASSA-PKCS1-v1_5", hash: "SHA-256" }, false, ["sign"]);
  const head = b64url(enc.encode(JSON.stringify({ alg: "RS256", typ: "JWT" })));
  const claims = b64url(enc.encode(JSON.stringify({ iat: now - 60, exp: now + 540, iss: String(appId) })));
  const sig = await crypto.subtle.sign("RSASSA-PKCS1-v1_5", key, enc.encode(`${head}.${claims}`));
  return `${head}.${claims}.${b64url(sig)}`;
}

async function gh(fetchImpl, method, path, token, body) {
  const res = await fetchImpl(API + path, {
    method,
    headers: { authorization: `Bearer ${token}`, accept: "application/vnd.github+json", "user-agent": UA, "x-github-api-version": "2022-11-28" },
    body: body ? JSON.stringify(body) : undefined,
  });
  if (!res.ok) throw new Error(`${method} ${path}: ${res.status}`);
  return res.status === 204 ? null : res.json();
}

async function installationTokenForRepo(env, repoFullName, permissions, fetchImpl = fetch) {
  const [owner, name] = String(repoFullName || "").split("/");
  if (!owner || !name) throw new Error("invalid repo");
  const jwt = await appJwt(env.COORDINATOR_APP_ID, env.COORDINATOR_PRIVATE_KEY);
  const inst = await gh(fetchImpl, "GET", `/repos/${owner}/${name}/installation`, jwt);
  const tok = await gh(fetchImpl, "POST", `/app/installations/${inst.id}/access_tokens`, jwt, {
    repositories: [name],
    permissions,
  });
  return { owner, name, token: tok.token };
}

async function installationToken(env, permissions, fetchImpl = fetch) {
  return installationTokenForRepo(env, env.DISPATCH_REPO, permissions, fetchImpl);
}

export async function dispatchAll(env, list, fetchImpl = fetch, eventType = "autoland") {
  const { owner, name, token } = await installationToken(env, { contents: "write" }, fetchImpl);
  for (const t of list) {
    await gh(fetchImpl, "POST", `/repos/${owner}/${name}/dispatches`, token, { event_type: eventType, client_payload: t });
  }
}

export async function dispatchReconcile(env, cron = "", fetchImpl = fetch) {
  const payload = cron ? { source: "router-cron", cron } : { source: "router-cron" };
  await dispatchAll(env, [payload], fetchImpl, "autoland-reconcile");
}

export async function dispatchHealth(env, cron = "", fetchImpl = fetch) {
  const payload = cron ? { source: "router-cron", cron } : { source: "router-cron" };
  await dispatchAll(env, [payload], fetchImpl, "autoland-health");
}

export function isReconcileSlot(scheduledTime) {
  if (!Number.isFinite(scheduledTime)) return false;
  const d = new Date(scheduledTime);
  return d.getUTCMinutes() < 30;
}

export function resolveScheduledTasks(controller = {}) {
  const cron = String(controller?.cron || "").trim();
  if (!cron || cron === LEGACY_RECONCILE_CRON) {
    return { runHealth: false, runReconcile: true };
  }
  if (cron === HEALTH_CRON) {
    return { runHealth: true, runReconcile: isReconcileSlot(controller?.scheduledTime) };
  }
  return { runHealth: true, runReconcile: true };
}

function positiveMinutes(val, fallback) {
  const n = Number(val);
  return Number.isFinite(n) && n > 0 ? n : fallback;
}

export function evaluateAutolandWatchdog(runs, repo, opts = {}) {
  const nowMs = Number.isFinite(opts.nowMs) ? opts.nowMs : Date.now();
  const maxStaleMinutes = positiveMinutes(opts.maxStaleMinutes, DEFAULT_MAX_STALE_MINUTES);
  const lookbackMinutes = positiveMinutes(opts.lookbackMinutes, DEFAULT_ALERT_LOOKBACK_MINUTES);
  const list = Array.isArray(runs) ? runs : [];

  let lastSuccessMs = null;
  let lastSuccessAt = null;
  const recentFailures = [];

  for (const run of list) {
    if (!run || typeof run !== "object") continue;
    const tsRaw = run.updated_at || run.created_at || "";
    const tsMs = Date.parse(tsRaw);
    const conclusion = run.conclusion || "";
    if (conclusion === "success" && Number.isFinite(tsMs)) {
      if (lastSuccessMs === null || tsMs > lastSuccessMs) {
        lastSuccessMs = tsMs;
        lastSuccessAt = tsRaw;
      }
      continue;
    }
    if (!ALERT_WORKFLOW_CONCLUSIONS.has(conclusion)) continue;
    const withinLookback = Number.isFinite(tsMs) && (nowMs - tsMs) <= lookbackMinutes * 60_000;
    if (!withinLookback) continue;
    const isStartupFailure = conclusion === "startup_failure";
    const isReconcileFailure = run.display_title === "autoland-reconcile";
    if (isStartupFailure || isReconcileFailure) {
      recentFailures.push({
        conclusion,
        title: run.display_title || run.name || "Autoland",
        event: run.event || "unknown",
        at: tsRaw || "-",
        url: run.html_url || "",
      });
    }
  }

  const startupFailures = recentFailures.filter((f) => f.conclusion === "startup_failure");
  const reconcileFailures = recentFailures.filter((f) => f.conclusion !== "startup_failure");
  // Single transient autoland-reconcile flake is suppressed; require >= 2 reconcile failures or startup_failure.
  const actionableFailures = [
    ...startupFailures,
    ...(reconcileFailures.length >= 2 ? reconcileFailures : []),
  ];

  const reasons = [];
  const stale = lastSuccessMs === null || (nowMs - lastSuccessMs) > maxStaleMinutes * 60_000;
  if (stale) {
    if (lastSuccessMs === null) {
      reasons.push(`Autoland 超过 ${maxStaleMinutes} 分钟无成功运行 (近期无成功记录)`);
    } else {
      const ageMin = Math.floor((nowMs - lastSuccessMs) / 60_000);
      reasons.push(`Autoland 已 ${ageMin} 分钟无成功运行 (阈值 ${maxStaleMinutes} 分钟，上次成功: ${lastSuccessAt})`);
    }
  }
  if (actionableFailures.length) {
    reasons.push(`近 ${lookbackMinutes} 分钟内检测到 ${actionableFailures.length} 次 Autoland 异常 (${actionableFailures.map((f) => f.conclusion).join(", ")})`);
  }
  if (!reasons.length) return null;

  const lines = [`[Autoland 告警] ${repo || "AgentOps"}`, ...reasons.map((r) => `- ${r}`)];
  for (const f of actionableFailures.slice(0, 3)) {
    lines.push(`- ${f.title} (${f.event}): ${f.conclusion} @ ${f.at}${f.url ? `\n  ${f.url}` : ""}`);
  }
  return lines.join("\n");
}

export async function checkAutolandWatchdog(env, fetchImpl = fetch, nowMs = Date.now()) {
  const { owner, name, token } = await installationToken(env, { actions: "read" }, fetchImpl);
  const data = await gh(fetchImpl, "GET", `/repos/${owner}/${name}/actions/workflows/autoland.yml/runs?per_page=50`, token);
  const msg = evaluateAutolandWatchdog(data?.workflow_runs || [], env.DISPATCH_REPO, {
    nowMs,
    maxStaleMinutes: env.AUTOLAND_MAX_STALE_MINUTES,
    lookbackMinutes: env.AUTOLAND_ALERT_LOOKBACK_MINUTES,
  });
  const sig = evaluateCronSignal("autoland-watchdog-state", Boolean(msg), nowMs, 1);
  if (sig.action === "alert" && msg) {
    const alerted = await sendTelegramAlert(env, msg, fetchImpl);
    return { alerted, message: msg };
  }
  if (sig.action === "recover") {
    const rec = `✅ [Autoland 已恢复] ${env.DISPATCH_REPO || "AgentOps"}\n- Autoland 健康检查已恢复正常。`;
    const alerted = await sendTelegramAlert(env, rec, fetchImpl);
    return { alerted, message: rec };
  }
  return { alerted: false, message: null };
}

const DEFAULT_COORDINATOR_LOGIN = "cgl-agent-coordinator[bot]";

export {
  ApprovalBatchStore,
  buildDecisionCardPayload,
  buildDeployApprovalCardPayload,
  buildDeployInitialKeyboard,
  buildInitialKeyboard,
  evaluatePatExpiries,
  formatPatExpiryReminder,
  handleTelegramWebhook,
  normalizeBotLogin,
  resolveLocale,
  resolveOwnerPat,
  signCallback,
  signDeployCallback,
  verifyCallback,
  verifyDeployCallback,
};

export function decisionCardAlert(p, coordinatorLogin = DEFAULT_COORDINATOR_LOGIN, locale = "en", interactive = false) {
  const payload = buildDecisionCardPayload(p, coordinatorLogin, locale, interactive);
  return payload ? payload.text : null;
}

export function isMonitoredRuntimeWorkflow(run, alertWorkflows = "", defaultBranch = "", repo = "") {
  if (!run || typeof run !== "object") return false;
  const event = String(run.event || "");
  if (IGNORED_ALERT_WORKFLOW_EVENTS.has(event)) return false;
  if (defaultBranch && run.head_branch && run.head_branch !== defaultBranch) return false;

  const workflowPath = String(run.path || run.workflow_path || "").trim();
  const file = normalizeWorkflowFile(workflowPath);
  const name = String(run.name || "").trim();
  const loweredName = name.toLowerCase();
  if (!file && !loweredName) return false;

  const custom = String(alertWorkflows || "")
    .split(/[\n,]+/)
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean);
  if (custom.length) {
    return (file && custom.includes(file)) || (loweredName && custom.includes(loweredName));
  }

  // 1) Explicit trading-path registry (always monitored on default branch, threshold = 1).
  if (workflowPath && lookupTradingPathWorkflow(repo, workflowPath)) return true;

  // 2) Explicit IGNORE registry (repo + workflow file, plus standard CI/governance filenames).
  if (workflowPath && lookupIgnoredWorkflow(repo, workflowPath)) return false;

  // 3) Fail-safe rule for default-branch `schedule`: every non-ignored scheduled workflow alerts (threshold = 2).
  if (event === "schedule") {
    if (workflowPath) return true;
    if (LEGACY_IGNORED_WORKFLOW_NAMES.has(loweredName) || LEGACY_IGNORED_NAME_RE.test(name)) return false;
    return true;
  }

  // 4) Non-schedule default-branch runs (push / workflow_dispatch / repository_dispatch):
  //    alert only on explicit production deploy/core-runtime workflows.
  if (workflowPath) {
    return PRODUCTION_NON_SCHEDULE_WORKFLOW_FILES.has(file);
  }
  if (LEGACY_IGNORED_WORKFLOW_NAMES.has(loweredName) || LEGACY_IGNORED_NAME_RE.test(name)) return false;
  return LEGACY_NON_SCHEDULE_DEPLOY_RE.test(name);
}

export function shouldAlertWorkflowRun(run, alertWorkflows = "", defaultBranch = "", repo = "") {
  if (!run || !ALERT_WORKFLOW_CONCLUSIONS.has(run.conclusion || "")) return false;
  return isMonitoredRuntimeWorkflow(run, alertWorkflows, defaultBranch, repo);
}

export function evaluateRuntimeWorkflowSignal(runs, currentRun, opts = {}) {
  if (!currentRun || typeof currentRun !== "object") {
    return { action: "suppress", reason: "missing_run", threshold: 2 };
  }
  const repo = String(opts.repo || "");
  const workflowPath = String(currentRun.path || currentRun.workflow_path || opts.workflowPath || "");
  const tradingPath = isTradingPathWorkflow(repo, workflowPath);
  const threshold = Number.isInteger(opts.threshold) && opts.threshold >= 1
    ? opts.threshold
    : (tradingPath ? 1 : 2);
  const curConclusion = String(currentRun.conclusion || "");
  const isFailure = ALERT_WORKFLOW_CONCLUSIONS.has(curConclusion);
  const isSuccess = curConclusion === "success";
  if (!isFailure && !isSuccess) {
    return { action: "suppress", reason: "non_terminal_conclusion", threshold, tradingPath };
  }

  // Merge currentRun into history, keep completed non-ignored runs with terminal conclusions, sort newest-first.
  const byId = new Map();
  const addRun = (r) => {
    if (!r || typeof r !== "object") return;
    if (IGNORED_ALERT_WORKFLOW_EVENTS.has(r.event || "")) return;
    const c = String(r.conclusion || "");
    if (c !== "success" && !ALERT_WORKFLOW_CONCLUSIONS.has(c)) return;
    const key = r.id != null ? String(r.id) : `${r.updated_at || r.created_at || ""}:${c}`;
    if (!byId.has(key)) byId.set(key, r);
  };
  addRun(currentRun);
  for (const r of (Array.isArray(runs) ? runs : [])) addRun(r);

  const ordered = [...byId.values()].sort((a, b) => {
    const ta = Date.parse(a.updated_at || a.created_at || "") || 0;
    const tb = Date.parse(b.updated_at || b.created_at || "") || 0;
    if (tb !== ta) return tb - ta;
    return Number(b.id || 0) - Number(a.id || 0);
  });

  const curKey = currentRun.id != null ? String(currentRun.id) : `${currentRun.updated_at || currentRun.created_at || ""}:${curConclusion}`;
  const curIdx = ordered.findIndex((r) => (r.id != null ? String(r.id) : `${r.updated_at || r.created_at || ""}:${r.conclusion || ""}`) === curKey);
  if (curIdx < 0) return { action: "suppress", reason: "not_found", threshold, tradingPath };

  if (isFailure) {
    // Count unbroken failure streak ending at currentRun (walking backwards in time = increasing index).
    const streak = [];
    for (let i = curIdx; i < ordered.length; i += 1) {
      if (ALERT_WORKFLOW_CONCLUSIONS.has(ordered[i].conclusion || "")) {
        streak.push(ordered[i]);
      } else {
        break;
      }
    }
    if (streak.length < threshold) {
      return {
        action: "suppress",
        reason: "below_consecutive_threshold",
        consecutiveFailures: streak.length,
        threshold,
        tradingPath,
      };
    }
    // Per-signal per-UTC-day dedupe: check if any older failure in the same streak already crossed threshold today.
    const today = utcDayKey(currentRun.updated_at || currentRun.created_at);
    const oldestFirst = [...streak].reverse();
    for (let pos = 0; pos < oldestFirst.length - 1; pos += 1) {
      const streakCountAtPos = pos + 1;
      if (streakCountAtPos >= threshold) {
        const dayAtPos = utcDayKey(oldestFirst[pos].updated_at || oldestFirst[pos].created_at);
        if (dayAtPos === today) {
          return {
            action: "suppress",
            reason: "deduped_today",
            consecutiveFailures: streak.length,
            threshold,
            tradingPath,
          };
        }
      }
    }
    return {
      action: "alert",
      consecutiveFailures: streak.length,
      threshold,
      tradingPath,
    };
  }

  // Success path: emit ONE recovery notice only if immediately preceded by an alerted failure streak (>= threshold).
  let priorFailures = 0;
  for (let i = curIdx + 1; i < ordered.length; i += 1) {
    if (ALERT_WORKFLOW_CONCLUSIONS.has(ordered[i].conclusion || "")) {
      priorFailures += 1;
    } else {
      break;
    }
  }
  if (priorFailures >= threshold) {
    return { action: "recover", priorFailures, threshold, tradingPath };
  }
  return { action: "suppress", reason: "healthy", priorFailures, threshold, tradingPath };
}

export async function resolveWorkflowRunAlert(
  env,
  p,
  fetchImpl = fetch,
  locale = "en",
) {
  const repo = p?.repository?.full_name;
  const run = p?.workflow_run;
  if (!repo || !run || p.action !== "completed") return null;
  const owners = String(env.ALLOWED_OWNERS || "").split(/[\s,]+/).filter(Boolean).map((o) => o.toLowerCase());
  if (!owners.includes(repo.split("/")[0].toLowerCase())) return null;
  const defaultBranch = p.repository?.default_branch || "";
  if (!isMonitoredRuntimeWorkflow(run, env.ALERT_WORKFLOWS || "", defaultBranch, repo)) return null;
  const conclusion = String(run.conclusion || "");
  if (conclusion !== "success" && !ALERT_WORKFLOW_CONCLUSIONS.has(conclusion)) return null;

  const tradingPath = isTradingPathWorkflow(repo, run.path || run.workflow_path || "");
  let runs = null;
  if (env.COORDINATOR_APP_ID && env.COORDINATOR_PRIVATE_KEY && run.workflow_id) {
    try {
      const { owner, name, token } = await installationTokenForRepo(env, repo, { actions: "read" }, fetchImpl);
      const branchQ = defaultBranch ? `&branch=${encodeURIComponent(defaultBranch)}` : "";
      const data = await gh(
        fetchImpl,
        "GET",
        `/repos/${owner}/${name}/actions/workflows/${run.workflow_id}/runs?per_page=10${branchQ}`,
        token,
      );
      runs = Array.isArray(data?.workflow_runs) ? data.workflow_runs : [];
    } catch (err) {
      console.error("workflow_run history lookup failed:", String(err));
      runs = null;
    }
  }

  if (runs === null) {
    // Without run history (e.g. unconfigured GitHub App creds or transient API outage):
    // alert fail-closed only for trading-path failures; never alert unverified single flakes or recoveries.
    if (ALERT_WORKFLOW_CONCLUSIONS.has(conclusion) && tradingPath) {
      return formatWorkflowAlert(repo, run, locale, { consecutiveFailures: 1 });
    }
    return null;
  }

  const decision = evaluateRuntimeWorkflowSignal(runs, run, { repo });
  if (decision.action === "alert") return formatWorkflowAlert(repo, run, locale, decision);
  if (decision.action === "recover") return formatWorkflowRecovery(repo, run, locale, decision);
  return null;
}

function pendingDeploymentIncludesOwner(entry, ownerLogin) {
  const want = String(ownerLogin || "").trim().toLowerCase();
  if (!want || !entry || typeof entry !== "object") return false;
  const reviewers = Array.isArray(entry.reviewers) ? entry.reviewers : [];
  return reviewers.some((r) => {
    if (!r || typeof r !== "object") return false;
    const type = String(r.type || "").toLowerCase();
    const login = String(r.reviewer?.login || "").trim().toLowerCase();
    return (!type || type === "user") && login === want;
  });
}

async function collectIncludedMergedPrs(fetchImpl, repo, headSha, workflowId, headBranch, token) {
  const byNum = new Map();
  const addPr = (num, title = "") => {
    const n = Number(num);
    if (!Number.isSafeInteger(n) || n < 1) return;
    if (!byNum.has(n) || (!byNum.get(n).title && title)) {
      byNum.set(n, { number: n, title: String(title || "").trim() });
    }
  };
  try {
    const headPrs = await gh(fetchImpl, "GET", `/repos/${repo}/commits/${headSha}/pulls`, token);
    if (Array.isArray(headPrs)) {
      for (const p of headPrs) {
        if (p && (p.merged_at || p.state === "closed")) addPr(p.number, p.title);
      }
    }
  } catch {
    // best-effort PR lookup
  }
  if (workflowId && headBranch) {
    try {
      const prevRuns = await gh(
        fetchImpl,
        "GET",
        `/repos/${repo}/actions/workflows/${workflowId}/runs?branch=${encodeURIComponent(headBranch)}&status=success&per_page=5`,
        token,
      );
      const list = Array.isArray(prevRuns?.workflow_runs) ? prevRuns.workflow_runs : [];
      const prev = list.find((r) => r && /^[0-9a-f]{40}$/i.test(String(r.head_sha || "")) && String(r.head_sha).toLowerCase() !== headSha);
      if (prev) {
        const cmp = await gh(fetchImpl, "GET", `/repos/${repo}/compare/${prev.head_sha}...${headSha}`, token);
        const commits = Array.isArray(cmp?.commits) ? cmp.commits : [];
        for (const c of commits.slice(-15)) {
          const subject = String(c?.commit?.message || "").split(/\r?\n/)[0] || "";
          const m = subject.match(/\(#(\d+)\)/);
          if (m) addPr(Number(m[1]), subject.replace(/\s*\(#\d+\)\s*$/, ""));
        }
      }
    } catch {
      // best-effort compare
    }
  }
  return [...byNum.values()].sort((a, b) => b.number - a.number);
}

export async function resolveDeploymentApprovalAlert(
  env,
  p,
  fetchImpl = fetch,
  locale = "en",
  interactive = false,
  nowMs = Date.now(),
) {
  if (!p || p.action !== "waiting") return null;
  const repo = p?.repository?.full_name;
  const job = p?.workflow_job;
  const runId = Number(job?.run_id);
  if (!repo || !job || !Number.isSafeInteger(runId) || runId < 1) return null;

  const owners = String(env.ALLOWED_OWNERS || "").split(/[\s,]+/).filter(Boolean).map((o) => o.toLowerCase());
  if (!owners.includes(repo.split("/")[0].toLowerCase())) return null;

  const ownerLogin = String(env.OWNER_LOGIN || env.AGENTOPS_OWNER_LOGIN || "").trim().toLowerCase();
  if (!ownerLogin) return null;

  let token = "";
  if (env.COORDINATOR_APP_ID && env.COORDINATOR_PRIVATE_KEY) {
    try {
      const tok = await installationTokenForRepo(env, repo, { actions: "read", contents: "read", pull_requests: "read" }, fetchImpl);
      token = tok.token;
    } catch (err) {
      console.error("deploy approval installation token failed:", String(err));
    }
  }
  if (!token) token = resolveOwnerPat(env, repo);
  if (!token) return null;

  let run;
  let pending;
  try {
    run = await gh(fetchImpl, "GET", `/repos/${repo}/actions/runs/${runId}`, token);
    pending = await gh(fetchImpl, "GET", `/repos/${repo}/actions/runs/${runId}/pending_deployments`, token);
  } catch (err) {
    console.error("deploy approval lookup failed:", String(err));
    return null;
  }

  const runStatus = String(run?.status || "").toLowerCase();
  const runConclusion = String(run?.conclusion || "").toLowerCase();
  if (!run || runStatus === "completed" || runStatus === "cancelled" || runConclusion === "cancelled") {
    return null;
  }
  if (!Array.isArray(pending) || !pending.length) return null;

  const ownerPending = pending.filter((entry) => pendingDeploymentIncludesOwner(entry, ownerLogin));
  if (!ownerPending.length) return null;

  // Send ONE card per (repo, runId, environmentId); ignore duplicate waiting events.
  const firstPending = ownerPending[0];
  const envId = Number(firstPending?.environment?.id);
  const envName = String(firstPending?.environment?.name || "");
  if (!Number.isSafeInteger(envId) || envId < 1 || !envName) return null;

  const dedupeKey = `${repo.toLowerCase()}#${runId}:${envId}`;
  const prevSent = sentDeployApprovalCards.get(dedupeKey);
  if (prevSent && (nowMs - prevSent) < DEPLOY_CARD_DEDUPE_MS) {
    return null;
  }

  const headSha = String(run.head_sha || job.head_sha || "").trim().toLowerCase();
  if (!/^[0-9a-f]{40}$/.test(headSha)) return null;

  const headBranch = String(run.head_branch || job.head_branch || p.repository?.default_branch || "main");
  const mergedPrs = await collectIncludedMergedPrs(fetchImpl, repo, headSha, run.workflow_id, headBranch, token);
  const card = buildDeployApprovalCardPayload(
    {
      repo,
      runId,
      envId,
      envName,
      workflowName: run.name || job.workflow_name || "Workflow",
      headSha,
      commitSubject: String(run.head_commit?.message || "").split(/\r?\n/)[0] || "",
      mergedPrs,
      triggeredBy: run.triggering_actor?.login || run.actor?.login || p.sender?.login || "unknown",
      runUrl: run.html_url || job.html_url || `https://github.com/${repo}/actions/runs/${runId}`,
    },
    locale,
    interactive,
  );
  if (!card) return null;
  sentDeployApprovalCards.set(dedupeKey, nowMs);
  return card;
}

export function telegramAlert(
  event,
  p,
  allowedOwners = "",
  coordinatorLogin = DEFAULT_COORDINATOR_LOGIN,
  alertWorkflows = "",
  locale = "en",
  interactive = false,
) {
  const repo = p.repository?.full_name;
  if (!repo) return null;
  const owners = allowedOwners.split(/[\s,]+/).filter(Boolean).map((o) => o.toLowerCase());
  if (!owners.includes(repo.split("/")[0].toLowerCase())) return null;
  if (event === "workflow_run") {
    const run = p.workflow_run;
    const defaultBranch = p.repository?.default_branch || "";
    if (p.action !== "completed" || !shouldAlertWorkflowRun(run, alertWorkflows, defaultBranch, repo)) return null;
    return formatWorkflowAlert(repo, run, locale);
  }
  // Escalations are announced once, from the decision card Autoland posts with the needs-human label.
  if (event === "issue_comment") return decisionCardAlert(p, coordinatorLogin, locale, interactive);
  return null;
}

export async function sendTelegramAlert(env, text, fetchImpl = fetch, replyMarkup = undefined) {
  return (await sendTelegramMessage(env, text, fetchImpl, replyMarkup)).sent;
}

// Like sendTelegramAlert but also returns the Telegram message id (when the API reports one).
export async function sendTelegramMessage(env, text, fetchImpl = fetch, replyMarkup = undefined) {
  const token = String(env.TELEGRAM_BOT_TOKEN || "").trim();
  const chatId = String(env.TELEGRAM_CHAT_ID || "").trim();
  if (!token || !chatId || !text) return { sent: false, messageId: undefined };
  const res = await fetchImpl(`${TELEGRAM_API}/bot${token}/sendMessage`, {
    method: "POST",
    headers: { "content-type": "application/json", "user-agent": UA },
    body: JSON.stringify({
      chat_id: chatId,
      text,
      disable_web_page_preview: true,
      ...(replyMarkup ? { reply_markup: replyMarkup } : {}),
    }),
  });
  if (!res.ok) throw new Error(`Telegram sendMessage: ${res.status}`);
  let messageId;
  try { messageId = (await res.json())?.result?.message_id; } catch { messageId = undefined; }
  return { sent: true, messageId };
}

export default {
  async fetch(request, env) {
    if (request.method !== "POST") return new Response("agentops-router\n", { status: 200 });
    const url = new URL(request.url);
    if (url.pathname === "/telegram") {
      return handleTelegramWebhook(request, env);
    }
    const body = await request.text();
    if (!(await verifySignature(env.WEBHOOK_SECRET, body, request.headers.get("x-hub-signature-256")))) {
      return new Response("bad signature\n", { status: 401 });
    }
    const event = request.headers.get("x-github-event") || "";
    let payload;
    try { payload = JSON.parse(body); } catch { return new Response("bad json\n", { status: 400 }); }
    const locale = resolveLocale(env.TELEGRAM_LOCALE);
    const interactive = Boolean(env.TELEGRAM_WEBHOOK_SECRET && env.TELEGRAM_OWNER_USER_ID);
    let alertText = null;
    let replyMarkup;
    let batchHandled = false;
    let afterSend;
    if (event === "workflow_run") {
      alertText = await resolveWorkflowRunAlert(env, payload, fetch, locale);
    } else if (event === "workflow_job") {
      const depCard = await resolveDeploymentApprovalAlert(env, payload, fetch, locale, interactive);
      if (depCard) {
        alertText = depCard.text;
        if (interactive) {
          replyMarkup = await buildDeployInitialKeyboard(depCard, env.TELEGRAM_WEBHOOK_SECRET);
        }
      }
    } else {
      alertText = telegramAlert(
        event,
        payload,
        env.ALLOWED_OWNERS || "",
        env.COORDINATOR_LOGIN || undefined,
        env.ALERT_WORKFLOWS || "",
        locale,
        interactive,
      );
      if (alertText && event === "issue_comment" && interactive) {
        const card = buildDecisionCardPayload(payload, env.COORDINATOR_LOGIN || undefined, locale, true);
        if (card) {
          replyMarkup = await buildInitialKeyboard(card, env.TELEGRAM_WEBHOOK_SECRET);
          // Two or more READY RED PRs share ONE batch card; any failure falls back to the single card.
          try {
            const batch = await maybeBatchCard(env, card, { locale });
            if (batch?.handled) batchHandled = true;
            else afterSend = batch?.afterSend;
          } catch (err) {
            console.error("batch card failed:", String(err));
          }
        }
      }
    }
    let alerted = batchHandled;
    if (alertText && !batchHandled) {
      try {
        const sent = await sendTelegramMessage(env, alertText, fetch, replyMarkup);
        alerted = sent.sent;
        if (sent.sent && afterSend) await afterSend(sent.messageId).catch(() => undefined);
      } catch (err) {
        console.error("telegram alert failed:", String(err));
      }
    }
    const seen = new Set();
    const reviewerLogins = env.REVIEWER_LOGINS || env.AGENTOPS_REVIEWER_LOGINS || "";
    const list = targets(event, payload, env.BUILDER_LOGIN, env.ALLOWED_OWNERS || "", reviewerLogins).filter((t) => !seen.has(t.repo + t.ref) && seen.add(t.repo + t.ref));
    const fixSeen = new Set();
    const fixList = autofixTargets(event, payload, env.BUILDER_LOGIN, env.ALLOWED_OWNERS || "").filter((t) => !fixSeen.has(t.repo + t.pr) && fixSeen.add(t.repo + t.pr));
    if (!list.length && !fixList.length) return new Response(null, { status: alerted ? 202 : 204 });
    try {
      if (list.length) await dispatchAll(env, list, fetch, "autoland");
      if (fixList.length) await dispatchAll(env, fixList, fetch, "builder-autofix");
    } catch (err) {
      console.error(String(err));
      return new Response("dispatch failed\n", { status: 502 });
    }
    return new Response(null, { status: 202 });
  },

  async scheduled(controller, env) {
    const cron = controller?.cron || "";
    const nowMs = Number.isFinite(controller?.scheduledTime) ? controller.scheduledTime : Date.now();
    const { runHealth, runReconcile } = resolveScheduledTasks(controller);
    let fatalErr = null;
    if (runHealth) {
      try {
        await dispatchHealth(env, cron);
        const rec = evaluateCronSignal("cron-health-dispatch", false, nowMs, 2);
        if (rec.action === "recover") {
          await sendTelegramAlert(env, `✅ [Autoland 已恢复] ${env.DISPATCH_REPO || "AgentOps"}\n- Health 检查定时触发已恢复正常。`);
        }
      } catch (err) {
        fatalErr = err;
        console.error("scheduled health dispatch failed:", String(err));
        const sig = evaluateCronSignal("cron-health-dispatch", true, nowMs, 2);
        if (sig.action === "alert") {
          try {
            await sendTelegramAlert(env, `[Autoland 告警] ${env.DISPATCH_REPO || "AgentOps"}\n- Health 检查定时触发连续失败 (${sig.consecutiveFailures} 次): ${String(err)}`);
          } catch (alertErr) {
            console.error("health telegram alert failed:", String(alertErr));
          }
        }
      }
    }
    if (runReconcile) {
      const scheduledMs = Number.isFinite(controller?.scheduledTime) ? controller.scheduledTime : Date.now();
      const scheduledDate = new Date(scheduledMs);
      if (scheduledDate.getUTCHours() === 9 && scheduledDate.getUTCMinutes() < 30 && env.OWNER_APPROVAL_PAT_EXPIRIES) {
        const patAlerts = evaluatePatExpiries(env.OWNER_APPROVAL_PAT_EXPIRIES, scheduledMs);
        const reminderText = formatPatExpiryReminder(patAlerts, env.TELEGRAM_LOCALE);
        if (reminderText) {
          try {
            await sendTelegramAlert(env, reminderText);
          } catch (alertErr) {
            console.error("pat expiry reminder failed:", String(alertErr));
          }
        }
      }
      try {
        await checkAutolandWatchdog(env, fetch, nowMs);
        const rec = evaluateCronSignal("cron-watchdog", false, nowMs, 2);
        if (rec.action === "recover") {
          await sendTelegramAlert(env, `✅ [Autoland 已恢复] ${env.DISPATCH_REPO || "AgentOps"}\n- Watchdog 健康检查已恢复正常。`);
        }
      } catch (err) {
        console.error("autoland watchdog failed:", String(err));
        const sig = evaluateCronSignal("cron-watchdog", true, nowMs, 2);
        if (sig.action === "alert") {
          try {
            await sendTelegramAlert(env, `[Autoland 告警] ${env.DISPATCH_REPO || "AgentOps"}\n- Watchdog 健康检查连续失败 (${sig.consecutiveFailures} 次): ${String(err)}`);
          } catch (alertErr) {
            console.error("watchdog telegram alert failed:", String(alertErr));
          }
        }
      }
      try {
        await dispatchReconcile(env, cron);
        const rec = evaluateCronSignal("cron-reconcile-dispatch", false, nowMs, 2);
        if (rec.action === "recover") {
          await sendTelegramAlert(env, `✅ [Autoland 已恢复] ${env.DISPATCH_REPO || "AgentOps"}\n- Reconcile 定时触发已恢复正常。`);
        }
      } catch (err) {
        fatalErr = fatalErr || err;
        console.error("scheduled reconcile failed:", String(err));
        const sig = evaluateCronSignal("cron-reconcile-dispatch", true, nowMs, 2);
        if (sig.action === "alert") {
          try {
            await sendTelegramAlert(env, `[Autoland 告警] ${env.DISPATCH_REPO || "AgentOps"}\n- Reconcile 定时触发连续失败 (${sig.consecutiveFailures} 次): ${String(err)}`);
          } catch (alertErr) {
            console.error("reconcile telegram alert failed:", String(alertErr));
          }
        }
      }
    }
    if (fatalErr) throw fatalErr;
  },
};
