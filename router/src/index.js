// AgentOps webhook router: turns Coordinator App webhooks into one Autoland run per pull request.
// It holds no merge logic. It verifies the webhook signature, maps the event to (repo, PR number
// or head sha), and sends repository_dispatch "autoland" to the AgentOps repository.

const API = "https://api.github.com";
const TELEGRAM_API = "https://api.telegram.org";
const UA = "agentops-router";
const enc = new TextEncoder();
const DISPATCH_STATUS_CONTEXTS = new Set(["risk-gate", "ai-review", "clearing-label"]);
const DISPATCH_SUITE_CONCLUSIONS = new Set(["success", "failure", "cancelled", "timed_out"]);
const ALERT_WORKFLOW_CONCLUSIONS = new Set(["failure", "timed_out", "startup_failure"]);
// PR runs and Dependabot update jobs ("dynamic") already show up on their pull requests.
const IGNORED_ALERT_WORKFLOW_EVENTS = new Set(["pull_request", "pull_request_target", "dynamic"]);
// Re-approval cards caused only by a stale base: an agent updates the branch, and the fresh head raises its own card if approval is still needed.
const SILENT_DECISION_REASONS = [/branch is behind base/i];
const DEFAULT_MAX_STALE_MINUTES = 150;
const DEFAULT_ALERT_LOOKBACK_MINUTES = 130;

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
      if (p.pull_request?.draft || !fromBuilder(p.pull_request)) return [];
      return [{ repo, ref: String(p.pull_request.number) }];
    case "pull_request_review":
      if (p.action !== "submitted" || !fromBuilder(p.pull_request)) return [];
      return [{ repo, ref: String(p.pull_request.number) }];
    case "issue_comment": {
      if (!["created", "edited"].includes(p.action)) return [];
      if (!p.issue?.pull_request || p.issue?.number == null) return [];
      if (p.issue.state && p.issue.state !== "open") return [];
      if (!fromBuilder(p.issue)) return [];
      if (!reviewers.includes(p.comment?.user?.login)) return [];
      if (!String(p.comment?.body || "").includes("<!-- ai-review-receipt:")) return [];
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
      if (p.state !== "success" || !/^[0-9a-f]{40}$/.test(p.sha || "")) return [];
      if (p.context && !DISPATCH_STATUS_CONTEXTS.has(p.context)) return [];
      const branches = (p.branches || []).map((b) => b.name);
      if (branches.length && branches.every((b) => b === p.repository.default_branch)) return [];
      return [{ repo, ref: p.sha }];
    }
    default:
      return [];
  }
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

  const zh = opts.locale === "zh-CN";
  const reasons = [];
  const stale = lastSuccessMs === null || (nowMs - lastSuccessMs) > maxStaleMinutes * 60_000;
  if (stale) {
    if (lastSuccessMs === null) {
      reasons.push(!zh ? `No recent successful Autoland runs` : `Autoland 超过 ${maxStaleMinutes} 分钟无成功运行 (近期无成功记录)`);
    } else {
      const ageMin = Math.floor((nowMs - lastSuccessMs) / 60_000);
      reasons.push(!zh ? `No successful Autoland run for ${ageMin} minutes` : `Autoland 已 ${ageMin} 分钟无成功运行 (阈值 ${maxStaleMinutes} 分钟，上次成功: ${lastSuccessAt})`);
    }
  }
  if (recentFailures.length) {
    reasons.push(!zh ? `${recentFailures.length} recent Autoland failures in ${lookbackMinutes} minutes` : `近 ${lookbackMinutes} 分钟内检测到 ${recentFailures.length} 次 Autoland 异常 (${recentFailures.map((f) => f.conclusion).join(", ")})`);
  }
  if (!reasons.length) return null;

  const lines = [`[Autoland ${zh ? "告警" : "alert"}] ${repo || "AgentOps"}`, ...reasons.map((r) => `- ${r}`)];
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
    locale: env.TELEGRAM_LOCALE,
    maxStaleMinutes: env.AUTOLAND_MAX_STALE_MINUTES,
    lookbackMinutes: env.AUTOLAND_ALERT_LOOKBACK_MINUTES,
  });
  if (!msg) return { alerted: false, message: null };
  const alerted = await sendTelegramAlert(env, msg, fetchImpl);
  return { alerted, message: msg };
}

// Owner-facing summary of an Autoland escalation, in plain Chinese: what, why, and what to tap.
const REASON_ZH = [
  [/changes the coordinator itself/i, "改动了 Autoland 自身（治理核心）"],
  [/merging this repository deploys/i, "合并后会触发部署"],
  [/changes owner paths/i, "改动了受保护路径（治理规则 / CODEOWNERS 等）"],
  [/GitHub refused the merge with 403|must merge manually/i, "GitHub 拒绝了自动合并"],
  [/\.github\/workflows/i, "修改了自动化任务，需要检查权限、运行环境和部署影响"],
  [/risk-gate/i, "风险门禁要求你批准"],
  [/no progress/i, "AI 多轮修复没有进展，需要你看一眼"],
  [/review service unavailable/i, "评审服务暂时不可用，先恢复服务，再重新评审当前版本。无需改代码或批准"],
  [/waiting too long/i, "等待超时"],
  [/Dependabot/i, "Dependabot 更新需要你决定"],
];
function pick(table, text, fallback) {
  for (const [re, zh] of table) if (re.test(text)) return zh;
  return fallback;
}

const DEFAULT_COORDINATOR_LOGIN = "cgl-agent-coordinator[bot]";
const FIELD_MAX = 200;

function clip(text, max = FIELD_MAX) {
  return text.length > max ? text.slice(0, max - 3) + "..." : text;
}

// One card list item, on one line: `- **Name**: value`.
function cardField(body, name) {
  const m = body.match(new RegExp(`^- \\*\\*${name}\\*\\*:[ \\t]*([^\\n]+)$`, "m"));
  return m ? clip(m[1].trim()) : "";
}

export function decisionCardAlert(p, coordinatorLogin = DEFAULT_COORDINATOR_LOGIN, env = {}) {
  const c = p.comment;
  const issue = p.issue;
  if (p.action !== "created" || !c || !issue) return null;
  if (String(c.user?.login || "").toLowerCase() !== String(coordinatorLogin).toLowerCase() || c.user?.type !== "Bot") return null;
  const body = String(c.body || "");
  const head = body.match(/^@\S+ needs a human: (.+?)\.?\s*$/m);
  if (!head) return null;
  const reason = head[1];
  if (SILENT_DECISION_REASONS.some((re) => re.test(reason))) return null;
  const revision = cardField(body, "Revision");
  const decision = cardField(body, "Decision");
  const validHead = /^[a-f0-9]{40}$/.test(revision);
  const approval = issue.pull_request && decision === "owner" && validHead;
  const zh = env.TELEGRAM_LOCALE === "zh-CN";
  const title = clip(String(issue.title || (zh ? "未提供标题" : "Untitled")).replace(/\s+/g, " "));
  const scope = cardField(body, "Diff scope");
  const ci = cardField(body, "CI checks");
  const ai = cardField(body, "AI review");
  if (env.TELEGRAM_MODE === "decisions") {
    const unique = ["Decision", "Revision", "CI checks", "AI review"].every(name =>
      body.split("\n").filter(line => line.startsWith(`- **${name}**:`)).length === 1);
    if (!approval || !unique || !/^[1-9]\d* passed, 0 failed$/.test(ci) || ai !== "clean (0 blocking findings)") return null;
  }
  if (!zh) {
    const lines = [
      `${approval ? "Your decision" : "Attention needed"} · ${p.repository.full_name}#${issue.number}`,
      title, clip(reason), scope, ci, ai,
      validHead ? `Check revision ${revision.slice(0, 12)}. Recheck if it changes.` : "",
    ];
    if (approval) {
      lines.push("Approval can allow automatic merge and deployment once other checks pass.",
        "Waiting leaves the change pending. It does not cancel work already started.",
        "Check the diff and reviews. Add owner-approved on GitHub only if you accept the risk.",
        issue.html_url && `${issue.html_url}/files`);
    } else {
      lines.push("Resolve the blockers first. Do not approve yet.");
    }
    return [...lines, issue.html_url].filter(Boolean).join("\n");
  }
  const lines = [
    `${approval ? "🟠 待你决定" : "🟡 需要你处理"} · ${p.repository.full_name}#${issue.number}`,
    `改动标题　${title}`,
    `原因　${pick(REASON_ZH, reason, "需要人工检查")}`,
  ];
  if (scope) lines.push(`规模　${scope.replace(/^(\d+) file\(s\)/, "$1 个文件")}`);
  if (ci) lines.push(`检查　${ci.replace(/^(\d+) passed, (\d+) failed$/, "$1 项通过，$2 项失败")}`);
  if (ai) lines.push(`AI 审查　${ai.startsWith("clean") ? "未发现阻塞问题，正式回执以 GitHub 为准" :
    ai === "exempt / pending" ? "待核对或获豁免" : ai.replace(" blocking finding(s)", " 个阻塞问题")}`);
  if (validHead) lines.push(`核对版本 ${revision.slice(0, 12)}，版本变化后重新检查。`);
  if (approval) {
    lines.push(/merging this repository deploys/i.test(reason)
      ? "批准后，其他检查通过时可能自动合并并触发部署。先确认环境和回退方案。"
      : "批准后，其他条件满足时可能自动合并。请另行确认是否触发部署。");
    lines.push("暂不批准，改动继续等待。已经运行的任务不会撤销。");
    lines.push("先看改动和完整评审。接受风险后由你在 GitHub 添加 owner-approved，有疑问请退回修改。");
    if (issue.html_url) lines.push(`查看差异 ${issue.html_url}/files`);
  } else if (decision === "manual") {
    lines.push("自动合并遇到权限限制。请核对保护规则和评审结果，勿跳过检查。");
  } else {
    lines.push("先处理阻塞，暂不审批。", validHead ? "完成检查后再看最新版本。" : "缺少当前版本的审批依据。");
  }
  if (issue.html_url) lines.push(issue.html_url);
  return lines.join("\n");
}

export function telegramAlert(event, p, allowedOwners = "", coordinatorLogin = DEFAULT_COORDINATOR_LOGIN, env = {}) {
  const repo = p.repository?.full_name;
  if (!repo) return null;
  const owners = allowedOwners.split(/[\s,]+/).filter(Boolean).map((o) => o.toLowerCase());
  if (!owners.includes(repo.split("/")[0].toLowerCase())) return null;
  if (event === "issue_comment") return decisionCardAlert(p, coordinatorLogin, env);
  if (env.TELEGRAM_MODE === "decisions") return null;
  const zh = env.TELEGRAM_LOCALE === "zh-CN";
  if (event === "repository") {
    const actions = new Map([
      ["created", "新建"], ["deleted", "删除"], ["archived", "归档"], ["unarchived", "恢复"],
      ["renamed", "改名"], ["transferred", "转移"], ["privatized", "改为私有"], ["publicized", "改为公开"],
    ]);
    if (!actions.has(p.action) || !Number.isSafeInteger(p.repository.id) || p.repository.id < 1) return null;
    if (!zh) return `Repository ${p.action} · ${repo}\nCheck registration and protections. No write access was granted.`;
    return [`仓库${actions.get(p.action)} · ${repo}`,
      "请核对登记和保护状态。本事件不会自动签发写权限或恢复旧授权。"].join("\n");
  }
  if (event === "workflow_run") {
    const run = p.workflow_run;
    if (p.action !== "completed" || !run) return null;
    if (!ALERT_WORKFLOW_CONCLUSIONS.has(run.conclusion || "")) return null;
    if (IGNORED_ALERT_WORKFLOW_EVENTS.has(run.event || "")) return null;
    // Only the default branch reports state the owner relies on; feature-branch failures surface on their PRs.
    const defaultBranch = p.repository?.default_branch;
    if (defaultBranch && run.head_branch && run.head_branch !== defaultBranch) return null;
    if (!zh) return [`Actions failure · ${repo}`, `${run.name || "unknown"} · ${run.conclusion}`, run.html_url].filter(Boolean).join("\n");
    const lines = [
      `⚠️ Actions 失败 · ${repo}`,
      `Workflow: ${run.name || "unknown"}（触发: ${run.event || "unknown"}，分支: ${run.head_branch || "-"}）`,
      `结论: ${run.conclusion}`,
      "你要做: 一般不用处理，只是告知；涉及部署、实盘或连续失败时打开日志看看",
    ];
    if (run.html_url) lines.push(run.html_url);
    return lines.join("\n");
  }
  return null;
}

// Cache a delivered alert until the same workflow and branch recover.
// The cache is local to each data center, so duplicates remain possible.
const FAILING_TTL_SECONDS = 14 * 24 * 3600;

function failingKey(p) {
  const run = p.workflow_run || {};
  const id = run.workflow_id ?? run.path ?? run.name ?? "unknown";
  return `https://agentops-router.invalid/failing/${encodeURIComponent(p.repository?.full_name || "")}/${encodeURIComponent(String(id))}/${encodeURIComponent(run.head_branch || "")}`;
}

export async function deliverWorkflowAlert(p, cache, send) {
  const key = failingKey(p);
  const recovered = p.workflow_run.conclusion === "success";
  try {
    if (recovered) await cache?.delete(key);
    else if (await cache?.match(key)) return false;
  } catch {
    console.error("Workflow alert cache unavailable");
  }
  if (recovered || !(await send())) return false;
  try {
    await cache?.put(key, new Response("1", { headers: { "cache-control": `max-age=${FAILING_TTL_SECONDS}` } }));
  } catch {
    console.error("Workflow alert could not be cached");
  }
  return true;
}

export async function sendTelegramAlert(env, text, fetchImpl = fetch, decision = false) {
  if (env.TELEGRAM_MODE === "decisions" && !decision) return false;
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
    }),
  });
  if (!res.ok) throw new Error(`Telegram sendMessage: ${res.status}`);
  return true;
}

export default {
  async fetch(request, env) {
    if (request.method !== "POST") return new Response("agentops-router\n", { status: 200 });
    const body = await request.text();
    if (!(await verifySignature(env.WEBHOOK_SECRET, body, request.headers.get("x-hub-signature-256")))) {
      return new Response("bad signature\n", { status: 401 });
    }
    const event = request.headers.get("x-github-event") || "";
    let payload;
    try { payload = JSON.parse(body); } catch { return new Response("bad json\n", { status: 400 }); }
    const alertText = telegramAlert(event, payload, env.ALLOWED_OWNERS || "", env.COORDINATOR_LOGIN || undefined, env);
    const send = () => sendTelegramAlert(env, alertText, fetch, event === "issue_comment");
    let alerted = false;
    try {
      if (event === "workflow_run" && (alertText || (payload.action === "completed" && payload.workflow_run?.conclusion === "success"))) {
        alerted = await deliverWorkflowAlert(payload, globalThis.caches?.default, send);
      } else if (alertText) {
        alerted = await send();
      }
    } catch {
      console.error("Telegram alert delivery failed");
    }
    const seen = new Set();
    const reviewerLogins = env.REVIEWER_LOGINS || env.AGENTOPS_REVIEWER_LOGINS || "";
    const list = targets(event, payload, env.BUILDER_LOGIN, env.ALLOWED_OWNERS || "", reviewerLogins).filter((t) => !seen.has(t.repo + t.ref) && seen.add(t.repo + t.ref));
    if (!list.length) return new Response(null, { status: alerted ? 202 : 204 });
    try {
      await dispatchAll(env, list);
    } catch (err) {
      console.error(String(err));
      return new Response("dispatch failed\n", { status: 502 });
    }
    return new Response(null, { status: 202 });
  },

  async scheduled(controller, env) {
    try {
      await checkAutolandWatchdog(env);
    } catch (err) {
      console.error("autoland watchdog failed:", String(err));
      try {
        await sendTelegramAlert(env, env.TELEGRAM_LOCALE === "zh-CN" ? "Watchdog 健康检查失败" : "Autoland health check failed");
      } catch (alertErr) {
        console.error("watchdog telegram alert failed:", String(alertErr));
      }
    }
    try {
      await dispatchReconcile(env, controller?.cron || "");
    } catch (err) {
      console.error("scheduled reconcile failed:", String(err));
      try {
        await sendTelegramAlert(env, env.TELEGRAM_LOCALE === "zh-CN" ? "Reconcile 定时触发失败" : "Scheduled Autoland reconciliation failed");
      } catch (alertErr) {
        console.error("reconcile telegram alert failed:", String(alertErr));
      }
      throw err;
    }
  },
};
