// AgentOps webhook router: turns Coordinator App webhooks into one Autoland run per pull request,
// and dispatches Builder autofix asynchronously when a Builder PR is labelled `agent:needs-fix`.
// It holds no merge logic. It verifies the webhook signature, maps the event to (repo, PR number
// or head sha), and sends repository_dispatch events to the AgentOps repository.

import {
  buildDecisionCardPayload,
  buildInitialKeyboard,
  evaluatePatExpiries,
  formatPatExpiryReminder,
  formatWorkflowAlert,
  handleTelegramWebhook,
  normalizeBotLogin,
  resolveLocale,
  resolveOwnerPat,
  signCallback,
  verifyCallback,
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
const IGNORED_ALERT_WORKFLOW_EVENTS = new Set(["pull_request", "pull_request_target"]);
// Background best-effort workers and routine hygiene runs never page the owner directly;
// unresolved PRs escalate through Autoland's Owner Decision Card instead.
const IGNORED_ALERT_WORKFLOW_NAMES = new Set([
  "builder autofix",
  "daily digest",
  "weekly merge report",
  "repository hygiene",
  "pr risk gate",
  "pr review signal",
  "governance pin audit",
]);
const CRITICAL_ALERT_WORKFLOW_RE = /\b(deploy(?:ment)?|release|rollback|live|trad(?:e|ing)|prod(?:uction)?|publish|autoland|router|heartbeat|runtime[- ]guard|dead-?man|token[- ]refresh|health[- ]monitor)\b|\brefresh\b.*\btoken\b/i;
const DEFAULT_MAX_STALE_MINUTES = 150;
const DEFAULT_ALERT_LOOKBACK_MINUTES = 130;
const HEALTH_CRON = "7,37 * * * *";
const LEGACY_RECONCILE_CRON = "23 */2 * * *";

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

async function installationToken(env, permissions, fetchImpl = fetch) {
  const [owner, name] = env.DISPATCH_REPO.split("/");
  const jwt = await appJwt(env.COORDINATOR_APP_ID, env.COORDINATOR_PRIVATE_KEY);
  const inst = await gh(fetchImpl, "GET", `/repos/${owner}/${name}/installation`, jwt);
  const tok = await gh(fetchImpl, "POST", `/app/installations/${inst.id}/access_tokens`, jwt, {
    repositories: [name],
    permissions,
  });
  return { owner, name, token: tok.token };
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
  if (recentFailures.length) {
    reasons.push(`近 ${lookbackMinutes} 分钟内检测到 ${recentFailures.length} 次 Autoland 异常 (${recentFailures.map((f) => f.conclusion).join(", ")})`);
  }
  if (!reasons.length) return null;

  const lines = [`[Autoland 告警] ${repo || "AgentOps"}`, ...reasons.map((r) => `- ${r}`)];
  for (const f of recentFailures.slice(0, 3)) {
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
  if (!msg) return { alerted: false, message: null };
  const alerted = await sendTelegramAlert(env, msg, fetchImpl);
  return { alerted, message: msg };
}

const DEFAULT_COORDINATOR_LOGIN = "cgl-agent-coordinator[bot]";

export {
  buildDecisionCardPayload,
  buildInitialKeyboard,
  evaluatePatExpiries,
  formatPatExpiryReminder,
  handleTelegramWebhook,
  normalizeBotLogin,
  resolveLocale,
  resolveOwnerPat,
  signCallback,
  verifyCallback,
};

export function decisionCardAlert(p, coordinatorLogin = DEFAULT_COORDINATOR_LOGIN, locale = "en", interactive = false) {
  const payload = buildDecisionCardPayload(p, coordinatorLogin, locale, interactive);
  return payload ? payload.text : null;
}

export function shouldAlertWorkflowRun(run, alertWorkflows = "") {
  if (!run || !ALERT_WORKFLOW_CONCLUSIONS.has(run.conclusion || "")) return false;
  if (IGNORED_ALERT_WORKFLOW_EVENTS.has(run.event || "")) return false;
  const name = String(run.name || "").trim();
  const lowered = name.toLowerCase();
  if (!lowered || IGNORED_ALERT_WORKFLOW_NAMES.has(lowered)) return false;
  const custom = String(alertWorkflows || "")
    .split(/[\n,]+/)
    .map((s) => s.trim().toLowerCase())
    .filter(Boolean);
  if (custom.length) return custom.includes(lowered);
  return CRITICAL_ALERT_WORKFLOW_RE.test(name);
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
    if (p.action !== "completed" || !shouldAlertWorkflowRun(run, alertWorkflows)) return null;
    return formatWorkflowAlert(repo, run, locale);
  }
  // Escalations are announced once, from the decision card Autoland posts with the needs-human label.
  if (event === "issue_comment") return decisionCardAlert(p, coordinatorLogin, locale, interactive);
  return null;
}

export async function sendTelegramAlert(env, text, fetchImpl = fetch, replyMarkup = undefined) {
  const token = String(env.TELEGRAM_BOT_TOKEN || "").trim();
  const chatId = String(env.TELEGRAM_CHAT_ID || "").trim();
  if (!token || !chatId || !text) return false;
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
  return true;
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
    const alertText = telegramAlert(
      event,
      payload,
      env.ALLOWED_OWNERS || "",
      env.COORDINATOR_LOGIN || undefined,
      env.ALERT_WORKFLOWS || "",
      locale,
      interactive,
    );
    let replyMarkup;
    if (alertText && event === "issue_comment" && interactive) {
      const card = buildDecisionCardPayload(payload, env.COORDINATOR_LOGIN || undefined, locale, true);
      if (card) replyMarkup = await buildInitialKeyboard(card, env.TELEGRAM_WEBHOOK_SECRET);
    }
    let alerted = false;
    if (alertText) {
      try {
        alerted = await sendTelegramAlert(env, alertText, fetch, replyMarkup);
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
    const { runHealth, runReconcile } = resolveScheduledTasks(controller);
    let fatalErr = null;
    if (runHealth) {
      try {
        await dispatchHealth(env, cron);
      } catch (err) {
        fatalErr = err;
        console.error("scheduled health dispatch failed:", String(err));
        try {
          await sendTelegramAlert(env, `[Autoland 告警] ${env.DISPATCH_REPO || "AgentOps"}\n- Health 检查定时触发失败: ${String(err)}`);
        } catch (alertErr) {
          console.error("health telegram alert failed:", String(alertErr));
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
        await checkAutolandWatchdog(env);
      } catch (err) {
        console.error("autoland watchdog failed:", String(err));
        try {
          await sendTelegramAlert(env, `[Autoland 告警] ${env.DISPATCH_REPO || "AgentOps"}\n- Watchdog 健康检查失败: ${String(err)}`);
        } catch (alertErr) {
          console.error("watchdog telegram alert failed:", String(alertErr));
        }
      }
      try {
        await dispatchReconcile(env, cron);
      } catch (err) {
        fatalErr = fatalErr || err;
        console.error("scheduled reconcile failed:", String(err));
        try {
          await sendTelegramAlert(env, `[Autoland 告警] ${env.DISPATCH_REPO || "AgentOps"}\n- Reconcile 定时触发失败: ${String(err)}`);
        } catch (alertErr) {
          console.error("reconcile telegram alert failed:", String(alertErr));
        }
      }
    }
    if (fatalErr) throw fatalErr;
  },
};
