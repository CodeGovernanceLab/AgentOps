// AgentOps webhook router: turns Coordinator App webhooks into one Autoland run per pull request,
// and dispatches Builder autofix asynchronously when a Builder PR is labelled `agent:needs-fix`.
// Manual merges require a signed two-step Owner action. It verifies the webhook signature, maps the event to (repo, PR number
// or head sha), and sends repository_dispatch events to the AgentOps repository.

import { ownerApi } from "./owner_evidence.js";
import { closedText } from "./pr_state.js";
import { routeOwnerEvents } from "./owner_events.js";
import { cardReceipt } from "./telegram_api.js";
import { buildDigestQueueNotice, daily, deliverDigestQueueNotice, remember, updateNotifications } from "./notifications.js";
import { buildExternalPrNotice, deliverExternalPrNotice, externalPrReviewTargets, isExternalPr } from "./external_pr.js";
import { handlePermitConsume, handlePermitRequest } from "./permit_card.js";
import { verifySignature } from "./signature.js";
export { hex, verifySignature } from "./signature.js";
import { dispatchAll, gh, installationToken } from "./github.js";
import { advisoryWait } from "./advisory.js";
export { dispatchAll };
export { appJwt, pemToDer, pkcs1ToPkcs8 } from "./github.js";
import { formatAutolandCheck, formatWatchdogAlert, ALERT_WORKFLOW_CONCLUSIONS, resolveWorkflowRunAlert, shouldAlertWorkflowRun, utcDayKey } from "./workflow_alerts.js";
export * from "./workflow_alerts.js";
import { routeDeploymentEvent } from "./deploy_events.js";
export { resolveDeploymentApprovalAlert } from "./deploy_lookup.js";
import { maybeBatchCard } from "./batch.js";
import { ApprovalBatchStore, batchStoreClient } from "./batch_store.js";
import {
  buildDecisionCardPayload,
  buildDeployApprovalCardPayload,
  buildDeployInitialKeyboard,
  buildInitialKeyboard,
  evaluatePatExpiries,
  formatPatExpiryReminder,
  formatWorkflowAlert,
  handleTelegramWebhook,
  normalizeBotLogin,
  resolveLocale,
  resolveOwnerPat,
  signCallback,
  signDeployCallback,
  verifyCallback,
  verifyDeployCallback,
} from "./telegram.js";

const TELEGRAM_API = "https://api.telegram.org";
const UA = "agentops-router";
const NEEDS_FIX_LABEL = "agent:needs-fix";
const OPS_LABEL_RE = /^agentops:(?:run|disable|enable)(?:\/[\w.-]+\.ya?ml)?$/;
const DISPATCH_STATUS_CONTEXTS = new Set(["risk-gate", "ai-review", "clearing-label"]);
const DISPATCH_SUITE_CONCLUSIONS = new Set(["success", "failure", "cancelled", "timed_out"]);
const DEFAULT_MAX_STALE_MINUTES = 150;
const DEFAULT_ALERT_LOOKBACK_MINUTES = 130;
const HEALTH_CRON = "7,37 * * * *";
const LEGACY_RECONCILE_CRON = "23 */2 * * *";
const cronSignalState = new Map();

export function resetRuntimeAlertState() {
  cronSignalState.clear();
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

// Map a webhook to the pull requests Autoland should evaluate.
const REVIEW_RECEIPT_MARKERS = [
  "<!-- ai-review-receipt:",
  "<!-- codex-review-receipt:",
  "<!-- codex-review-state:",
];

export function targets(event, p, builderLogin, allowedOwners = "", reviewerLogins = "") {
  // Fail closed: without an allowlist nothing is dispatched.
  if (!allowedNotification(p, allowedOwners)) return [];
  const repo = p.repository.full_name;
  const authors = String(builderLogin || "").split(/[\s,]+/).filter(Boolean);
  const reviewers = String(reviewerLogins || "").split(/[\s,]+/).filter(Boolean);
  const fromBuilder = (pr) => authors.includes(pr?.user?.login);
  switch (event) {
    case "pull_request": return pullRequestTargets(p, repo, fromBuilder);
    case "pull_request_review":
      if (p.action !== "submitted" || !fromBuilder(p.pull_request)) return [];
      return [{ repo, ref: String(p.pull_request.number) }];
    case "issues": return opsTargets(p, repo, fromBuilder);
    case "issue_comment": return receiptTargets(p, repo, fromBuilder, reviewers);
    case "check_suite": return suiteTargets(p, repo);
    case "status": return statusTargets(p, repo);
    default: return [];
  }
}

function pullRequestTargets(p, repo, fromBuilder) {
  if (!["opened", "reopened", "ready_for_review", "labeled", "unlabeled"].includes(p.action)) return [];
  if (p.action === "labeled" && p.label?.name === NEEDS_FIX_LABEL) return [];
  if (p.pull_request?.draft || !fromBuilder(p.pull_request)) return [];
  return [{ repo, ref: String(p.pull_request.number) }];
}

function opsTargets(p, repo, fromBuilder) {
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

function receiptTargets(p, repo, fromBuilder, reviewers) {
  if (!["created", "edited"].includes(p.action)) return [];
  if (!p.issue?.pull_request || p.issue?.number == null) return [];
  if (p.issue.state && p.issue.state !== "open") return [];
  if (!fromBuilder(p.issue)) return [];
  if (!reviewers.includes(p.comment?.user?.login)) return [];
  const commentBody = String(p.comment?.body || "");
  if (!REVIEW_RECEIPT_MARKERS.some((marker) => commentBody.includes(marker))) return [];
  return [{ repo, ref: String(p.issue.number) }];
}

function suiteTargets(p, repo) {
  const s = p.check_suite;
  if (p.action !== "completed" || !s) return [];
  if (s.conclusion && !DISPATCH_SUITE_CONCLUSIONS.has(s.conclusion)) return [];
  const prs = (s.pull_requests || []).filter((pr) => pr.base?.repo?.full_name === repo || !pr.base?.repo);
  if (prs.length) return prs.map((pr) => ({ repo, ref: String(pr.number) }));
  // Default-branch suites carry no PR (including Autoland's own runs): nothing to land.
  if (!s.head_branch || s.head_branch === p.repository.default_branch) return [];
  return /^[0-9a-f]{40}$/.test(s.head_sha || "") ? [{ repo, ref: s.head_sha }] : [];
}

function statusTargets(p, repo) {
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

// Map a `pull_request` labeled `agent:needs-fix` webhook to an immediate Builder autofix dispatch.
export function autofixTargets(event, p, builderLogin, allowedOwners = "") {
  if (event !== "pull_request" || p.action !== "labeled") return [];
  if (p.label?.name !== NEEDS_FIX_LABEL) return [];
  if (!allowedNotification(p, allowedOwners)) return [];
  const repo = p.repository.full_name;
  const authors = String(builderLogin || "").split(/[\s,]+/).filter(Boolean);
  const pr = p.pull_request;
  if (!pr || pr.draft || pr.state === "closed" || pr.number == null) return [];
  if (!authors.includes(pr.user?.login)) return [];
  return [{ repo, pr: String(pr.number) }];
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

function recentFailure(run, tsRaw, tsMs, cutoff) {
  const { conclusion } = run;
  if (!ALERT_WORKFLOW_CONCLUSIONS.has(conclusion)) return;
  if (!Number.isFinite(tsMs) || tsMs < cutoff) return;
  const isStartupFailure = conclusion === "startup_failure";
  const isReconcileFailure = run.display_title === "autoland-reconcile";
  if (isStartupFailure || isReconcileFailure) {
    return {
      conclusion,
      title: run.display_title || run.name || "Autoland",
      event: run.event || "unknown",
      at: tsRaw || "-",
      url: run.html_url || "",
    };
  }
}

function watchdogHistory(list, nowMs, lookbackMinutes) {
  let lastSuccessMs = null;
  let lastSuccessAt = null;
  const recentFailures = [];
  const cutoff = nowMs - lookbackMinutes * 60_000;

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
    const failure = recentFailure(run, tsRaw, tsMs, cutoff);
    if (failure) recentFailures.push(failure);
  }
  return { lastSuccessMs, lastSuccessAt, recentFailures };
}

export function evaluateAutolandWatchdog(runs, repo, opts = {}) {
  const nowMs = Number.isFinite(opts.nowMs) ? opts.nowMs : Date.now();
  const maxStaleMinutes = positiveMinutes(opts.maxStaleMinutes, DEFAULT_MAX_STALE_MINUTES);
  const lookbackMinutes = positiveMinutes(opts.lookbackMinutes, DEFAULT_ALERT_LOOKBACK_MINUTES);
  const list = Array.isArray(runs) ? runs : [];

  const { lastSuccessMs, lastSuccessAt, recentFailures } = watchdogHistory(list, nowMs, lookbackMinutes);
  const startupFailures = recentFailures.filter((f) => f.conclusion === "startup_failure");
  const reconcileFailures = recentFailures.filter((f) => f.conclusion !== "startup_failure");
  // Single transient autoland-reconcile flake is suppressed; require >= 2 reconcile failures or startup_failure.
  const actionableFailures = [
    ...startupFailures,
    ...(reconcileFailures.length >= 2 ? reconcileFailures : []),
  ];

  const stale = lastSuccessMs === null || (nowMs - lastSuccessMs) > maxStaleMinutes * 60_000;
  if (!stale && !actionableFailures.length) return null;
  return formatWatchdogAlert(repo, opts.locale, {
    stale, nowMs, lastSuccessMs, lastSuccessAt, maxStaleMinutes, lookbackMinutes, actionableFailures,
  });
}

export async function checkAutolandWatchdog(env, fetchImpl = fetch, nowMs = Date.now()) {
  const { owner, name, token } = await installationToken(env, { actions: "read" }, fetchImpl);
  const data = await gh(fetchImpl, "GET", `/repos/${owner}/${name}/actions/workflows/autoland.yml/runs?per_page=50`, token);
  const msg = evaluateAutolandWatchdog(data?.workflow_runs || [], env.DISPATCH_REPO, {
    nowMs,
    locale: env.TELEGRAM_LOCALE,
    maxStaleMinutes: env.AUTOLAND_MAX_STALE_MINUTES,
    lookbackMinutes: env.AUTOLAND_ALERT_LOOKBACK_MINUTES,
  });
  const sig = evaluateCronSignal("autoland-watchdog-state", Boolean(msg), nowMs, 1);
  if (sig.action === "alert" && msg) {
    const alerted = await sendTelegramAlert(env, msg, fetchImpl);
    return { alerted, message: msg };
  }
  if (sig.action === "recover") {
    const rec = formatAutolandCheck(env, "Autoland");
    const alerted = await sendTelegramAlert(env, rec, fetchImpl);
    return { alerted, message: rec };
  }
  return { alerted: false, message: null };
}

const DEFAULT_COORDINATOR_LOGIN = "cgl-agent-coordinator[bot]";

export {
  ApprovalBatchStore,
  buildDecisionCardPayload,
  buildDigestQueueNotice,
  buildDeployApprovalCardPayload,
  buildDeployInitialKeyboard,
  buildExternalPrNotice,
  buildInitialKeyboard,
  deliverExternalPrNotice,
  evaluatePatExpiries,
  externalPrReviewTargets,
  formatPatExpiryReminder,
  handleTelegramWebhook,
  isExternalPr,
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

function allowedNotification(p, allowedOwners) {
  const repo = p.repository?.full_name;
  const owners = String(allowedOwners || "").toLowerCase().split(/[\s,]+/).filter(Boolean);
  return repo && owners.includes(repo.split("/")[0].toLowerCase());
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
  if (!allowedNotification(p, allowedOwners)) return null;
  const repo = p.repository.full_name;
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
  if (replyMarkup) return { sent: true, messageId: (await cardReceipt(res)).result.message_id };
  if (!res.ok) throw new Error(`Telegram sendMessage: ${res.status}`);
  let messageId;
  try { messageId = (await res.json())?.result?.message_id; } catch { messageId = undefined; }
  return { sent: true, messageId };
}

async function deliverAlerts(event, payload, env) {
  await updateNotifications(event, payload, env).catch(() => console.error("notification update failed"));
  const locale = resolveLocale(env.TELEGRAM_LOCALE);
  if (event === "workflow_run") {
    const text = await resolveWorkflowRunAlert(env, payload, fetch, locale);
    if (!text) return false;
    return sendTelegramAlert(env, text).catch(() => {
      console.error("telegram alert failed");
      return false;
    });
  }
  if (!allowedNotification(payload, env.ALLOWED_OWNERS)) return false;
  if (event === "pull_request") {
    const extAlerted = await deliverExternalPrNotice(payload, env, locale);
    if (extAlerted) return true;
  }
  const interactive = Boolean(env.TELEGRAM_WEBHOOK_SECRET && env.TELEGRAM_OWNER_USER_ID);
  const card = event === "issue_comment" && buildDecisionCardPayload(payload, env.COORDINATOR_LOGIN || undefined, locale, interactive);
  const handled = await routeOwnerEvents(event, payload, env, card, deliverDecision).catch(() => {
    console.warn("Owner card lookup failed");
    return payload.issue?.labels?.some(l => l.name === "owner-approved") ? false : null;
  });
  if (handled !== null) {
    if (!handled && !card && event === "issue_comment") {
      return deliverDigestQueueNotice(payload, env, locale);
    }
    return handled;
  }
  if (!card) return event === "issue_comment" ? deliverDigestQueueNotice(payload, env, locale) : false;
  if (card.isPr) {
    const live = card.live || await ownerApi(env, card.repo, fetch)?.get("pulls/" + card.pr).catch(() => null);
    if (closedText(live || payload.issue) || (!live && payload.issue.pull_request.merged_at)) return false;
  }
  return deliverDecision(env, card, locale, interactive);
}

async function deliverDecision(env, card, locale, interactive) {
  let replyMarkup;
  let afterSend;
  if (interactive) {
    replyMarkup = await buildInitialKeyboard(card, env.TELEGRAM_WEBHOOK_SECRET);
    try {
      const batch = await maybeBatchCard(env, card, { locale });
      if (batch?.closed) return false;
      if (batch?.handled && batch.batch.items.some(it =>
        it.repo === card.meta.repo && it.pr === card.meta.pr && it.head === card.meta.head_sha)) return true;
      afterSend = batch?.afterSend;
    } catch (err) {
      console.error("batch card failed:", String(err));
    }
  }
  try {
    const sent = await sendTelegramMessage(env, card.text, fetch, replyMarkup);
    if (!sent.sent) return false;
    await remember(env, card, sent.messageId).catch(() => console.warn("card tracking failed"));
    if (afterSend) await afterSend(sent.messageId).catch(() => undefined);
    return true;
  } catch (err) {
    console.error("telegram alert failed");
    if (interactive && !err?.rejected) return null;
    return false;
  }
}

async function dispatchEvent(event, payload, env, alerted) {
  const seen = new Set();
  const reviewerLogins = env.REVIEWER_LOGINS || env.AGENTOPS_REVIEWER_LOGINS || "";
  const list = targets(event, payload, env.BUILDER_LOGIN, env.ALLOWED_OWNERS || "", reviewerLogins).filter((t) => !seen.has(t.repo + t.ref) && seen.add(t.repo + t.ref));
  const fixSeen = new Set();
  const fixList = autofixTargets(event, payload, env.BUILDER_LOGIN, env.ALLOWED_OWNERS || "").filter((t) => !fixSeen.has(t.repo + t.pr) && fixSeen.add(t.repo + t.pr));
  const extSeen = new Set();
  const extList = externalPrReviewTargets(
    event,
    payload,
    env.BUILDER_LOGIN,
    env.ALLOWED_OWNERS || "",
    env.COORDINATOR_LOGIN || undefined,
  ).filter((t) => !extSeen.has(t.repo + t.pr + t.head_sha) && extSeen.add(t.repo + t.pr + t.head_sha));
  if (!list.length && !fixList.length && !extList.length) return new Response(null, { status: alerted ? 202 : 204 });
  try {
    if (list.length) await dispatchAll(env, list, fetch, "autoland");
    if (fixList.length) await dispatchAll(env, fixList, fetch, "builder-autofix");
    if (extList.length) await dispatchAll(env, extList, fetch, "external-pr-review");
  } catch (err) {
    console.error(String(err));
    return new Response("dispatch failed\n", { status: 502 });
  }
  return new Response(null, { status: 202 });
}

async function scheduleAdvisory(payload, env) {
  const wait = advisoryWait(env, payload);
  if (!wait) return;
  const name = "advisory:" + wait.repo.toLowerCase() + "#" + wait.ref;
  await batchStoreClient(env, name)?.call("advisory", wait);
}

export default {
  async fetch(request, env) {
    if (request.method !== "POST") return new Response("agentops-router\n", { status: 200 });
    const url = new URL(request.url);
    if (url.pathname === "/daily") return daily(request, env);
    if (url.pathname === "/permit/request") return handlePermitRequest(request, env);
    if (url.pathname === "/permit/consume") return handlePermitConsume(request, env);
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
    if (event === "issue_comment") {
      await scheduleAdvisory(payload, env).catch(() => console.error("Advisory alarm scheduling failed"));
    }
    const deployment = await routeDeploymentEvent(event, payload, env).catch(() => {
      console.error("deployment notification failed");
      return null;
    });
    const alerted = await deliverAlerts(event, payload, env);
    if (deployment === null) return new Response("deployment notification failed\n", { status: 502 });
    return dispatchEvent(event, payload, env, alerted || deployment);
  },

  async scheduled(controller, env) {
    const cron = controller?.cron || "";
    const nowMs = Number.isFinite(controller?.scheduledTime) ? controller.scheduledTime : Date.now();
    const { runHealth, runReconcile } = resolveScheduledTasks(controller);
    const healthError = runHealth && await scheduledHealth(env, cron, nowMs);
    let reconcileError;
    if (runReconcile) {
      await scheduledReminder(env, controller);
      await scheduledWatchdog(env, nowMs);
      reconcileError = await scheduledReconcile(env, cron, nowMs);
    }
    if (healthError || reconcileError) throw healthError || reconcileError;
  },
};

async function scheduledHealth(env, cron, nowMs) {
  try {
    await dispatchHealth(env, cron);
    const rec = evaluateCronSignal("cron-health-dispatch", false, nowMs, 2);
    if (rec.action === "recover") {
      await sendTelegramAlert(env, formatAutolandCheck(env, "Health"));
    }
  } catch (err) {
    console.error("scheduled health dispatch failed:", String(err));
    const sig = evaluateCronSignal("cron-health-dispatch", true, nowMs, 2);
    if (sig.action === "alert") {
      try {
        await sendTelegramAlert(env, formatAutolandCheck(env, "Health", sig.consecutiveFailures, err));
      } catch (alertErr) {
        console.error("health telegram alert failed:", String(alertErr));
      }
    }
    return err;
  }
}

async function scheduledReminder(env, controller) {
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
}

async function scheduledWatchdog(env, nowMs) {
  try {
    await checkAutolandWatchdog(env, fetch, nowMs);
    const rec = evaluateCronSignal("cron-watchdog", false, nowMs, 2);
    if (rec.action === "recover") {
      await sendTelegramAlert(env, formatAutolandCheck(env, "Watchdog"));
    }
  } catch (err) {
    console.error("autoland watchdog failed:", String(err));
    const sig = evaluateCronSignal("cron-watchdog", true, nowMs, 2);
    if (sig.action === "alert") {
      try {
        await sendTelegramAlert(env, formatAutolandCheck(env, "Watchdog", sig.consecutiveFailures, err));
      } catch (alertErr) {
        console.error("watchdog telegram alert failed:", String(alertErr));
      }
    }
  }
}

async function scheduledReconcile(env, cron, nowMs) {
  try {
    await dispatchReconcile(env, cron);
    const rec = evaluateCronSignal("cron-reconcile-dispatch", false, nowMs, 2);
    if (rec.action === "recover") {
      await sendTelegramAlert(env, formatAutolandCheck(env, "Reconcile"));
    }
  } catch (err) {
    console.error("scheduled reconcile failed:", String(err));
    const sig = evaluateCronSignal("cron-reconcile-dispatch", true, nowMs, 2);
    if (sig.action === "alert") {
      try {
        await sendTelegramAlert(env, formatAutolandCheck(env, "Reconcile", sig.consecutiveFailures, err));
      } catch (alertErr) {
        console.error("reconcile telegram alert failed:", String(alertErr));
      }
    }
    return err;
  }
}
