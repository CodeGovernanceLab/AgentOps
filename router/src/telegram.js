// Telegram i18n formatting, signed callback tokens, and two-step owner approval handler.
// Pure WebCrypto + fetch; zero external dependencies and no KV storage required.

const API = "https://api.github.com";
const TELEGRAM_API = "https://api.telegram.org";
const UA = "agentops-router";
const enc = new TextEncoder();

const DEFAULT_COORDINATOR_LOGIN = "cgl-agent-coordinator[bot]";
const FIELD_MAX = 260;
const INITIAL_TTL_SEC = 72 * 3600;
const CONFIRM_TTL_SEC = 5 * 60;

const REASON_MAP = [
  [/changes the coordinator itself/i, { en: "Modifies Autoland coordinator itself (core governance)", zh: "改动了 Autoland 自身（治理核心）" }],
  [/merging this repository deploys/i, { en: "Merging triggers a production deployment", zh: "合并后会直接触发部署" }],
  [/changes owner paths/i, { en: "Touches protected trust-root / governance paths", zh: "改动了受保护路径（治理规则 / 权限 / 认证等）" }],
  [/GitHub refused the merge with 403|must merge manually/i, { en: "GitHub refused automated merge (manual merge needed)", zh: "GitHub 拒绝了自动合并（需手工合并）" }],
  [/\.github\/workflows/i, { en: "Modifies privileged workflow (secrets / env / write scope)", zh: "改动了有特权的 workflow（密钥 / 环境 / 写权限）" }],
  [/risk-gate/i, { en: "Risk gate requires explicit owner approval", zh: "风险门禁要求你明确批准" }],
  [/no progress/i, { en: "Agent fix loop made no progress", zh: "AI 多轮修复没有进展，需要你介入" }],
  [/waiting too long/i, { en: "Timed out waiting for required checks or review", zh: "等待超时" }],
  [/private gate missing/i, { en: "Repository is missing its private check config; cannot auto-merge", zh: "该仓库缺少私有自动检查配置，系统无法自动放行" }],
  [/Dependabot/i, { en: "Dependabot update requires owner decision", zh: "Dependabot 更新需要你决定" }],
];

const ACTION_MAP = [
  [/must merge manually/i, { en: "Add owner-approved and click Merge on GitHub", zh: "确认后在 GitHub 勾选 owner-approved 并点击合并" }],
  [/Add `owner-approved`/i, { en: "Approve below (2-step) or add owner-approved on GitHub", zh: "点下方按钮（二步确认）或在 GitHub 勾选 owner-approved" }],
  [/Review blockers/i, { en: "Inspect blockers on GitHub, hold, or close the PR", zh: "查看阻塞原因后决定暂缓、指导修复或直接关闭" }],
];

const COPY = {
  en: {
    needOwner: "Action needed",
    reason: "Why",
    brief: "Independent diff brief",
    authorNote: "Author note",
    sensitive: "Sensitive files",
    scope: "Scope",
    ci: "CI",
    ai: "AI review",
    head: "Head",
    nextStep: "Next step",
    fallbackReason: "Owner decision required",
    fallbackAction: "Open link to review Autoland details",
    wfTitle: "Critical Actions failed",
    wfLine: (name, ev, branch) => `Workflow: ${name} (event: ${ev}, branch: ${branch})`,
    wfConclusion: (c) => `Conclusion: ${c}`,
    wfNext: "Next step: Affects deployment, live ops, or core governance; inspect logs to verify or roll back",
    btnApprove: "✅ Approve & Merge",
    btnHold: "⏸ Hold",
    btnClose: "❌ Close PR",
    btnDiff: "🔗 View Diff",
    btnConfirmApprove: (shortSha) => `✅ Confirm Approve (${shortSha})`,
    btnConfirmClose: (shortSha) => `❌ Confirm Close (${shortSha})`,
    btnCancel: "↩️ Cancel",
    confirmApproveHeader: "⚠️ TWO-STEP CONFIRMATION · APPROVE & MERGE",
    confirmCloseHeader: "⚠️ TWO-STEP CONFIRMATION · CLOSE PR",
    confirmDeployWarn: "🚨 WARNING: Merging this PR may trigger a deployment or touch core governance.",
    confirmApproveEffect: (ref, shortSha) => `Confirming will add \`owner-approved\` to ${ref} at head ${shortSha} so Autoland merges it. Valid for 5 minutes.`,
    confirmCloseEffect: (ref, shortSha) => `Confirming will close ${ref} (head ${shortSha}) without merging. Valid for 5 minutes.`,
    doneApproved: (ref, shortSha) => `✅ Approved ${ref} (${shortSha}). Added owner-approved; Autoland will merge automatically.`,
    doneHeld: (ref) => `⏸ Placed ${ref} on hold (do-not-merge/hold). Autoland will not merge it.`,
    doneClosed: (ref, shortSha) => `❌ Closed ${ref} (${shortSha}).`,
    errExpired: "Button expired. Open the PR on GitHub or wait for the next escalation.",
    errHeadChanged: (cur) => `Blocked: PR head changed to ${cur}. Inspect the new commit before approving.`,
    errNotOpen: (state) => `No action taken: PR is already ${state}.`,
    errNoPat: "OWNER_APPROVAL_PAT is not configured on the router.",
    errUnauthorized: "Unauthorized action.",
    errBadToken: "Invalid or tampered callback signature.",
    toastStep2: "Please review the summary and click Confirm within 5 minutes.",
    toastCancelled: "Cancelled.",
    toastDone: "Done.",
  },
  zh: {
    needOwner: "需要你拍板",
    reason: "触发红线",
    brief: "独立 Diff 解读",
    authorNote: "作者自述",
    sensitive: "涉及敏感文件",
    scope: "改动规模",
    ci: "CI 检查",
    ai: "独立 AI 审查",
    head: "Head",
    nextStep: "操作说明",
    fallbackReason: "需要你决定",
    fallbackAction: "打开链接查看 Autoland 说明",
    wfTitle: "关键 Actions 失败",
    wfLine: (name, ev, branch) => `Workflow: ${name}（触发: ${ev}，分支: ${branch}）`,
    wfConclusion: (c) => `结论: ${c}`,
    wfNext: "你要做: 涉及部署、实盘或治理核心，请打开日志确认是否需要介入或回滚",
    btnApprove: "✅ 批准并合入",
    btnHold: "⏸ 暂缓",
    btnClose: "❌ 关闭 PR",
    btnDiff: "🔗 看 Diff",
    btnConfirmApprove: (shortSha) => `✅ 确认批准 (${shortSha})`,
    btnConfirmClose: (shortSha) => `❌ 确认关闭 (${shortSha})`,
    btnCancel: "↩️ 取消",
    confirmApproveHeader: "⚠️ 二步确认 · 批准并合入 main",
    confirmCloseHeader: "⚠️ 二步确认 · 关闭 PR",
    confirmDeployWarn: "🚨 高风险提示：合并该 PR 可能触发生产部署或修改治理核心。",
    confirmApproveEffect: (ref, shortSha) => `确认后将给 ${ref}（精确提交 ${shortSha}）打上 owner-approved，Autoland 随后自动合并。5 分钟内有效。`,
    confirmCloseEffect: (ref, shortSha) => `确认后将直接关闭 ${ref}（提交 ${shortSha}），不会合入代码。5 分钟内有效。`,
    doneApproved: (ref, shortSha) => `✅ 已批准 ${ref}（${shortSha}），已打上 owner-approved，Autoland 将自动合并。`,
    doneHeld: (ref) => `⏸ 已暂缓 ${ref}（已加 do-not-merge/hold），Autoland 不会自动合并。`,
    doneClosed: (ref, shortSha) => `❌ 已关闭 ${ref}（${shortSha}）。`,
    errExpired: "确认已过期，请直接打开 GitHub 或等待最新卡片。",
    errHeadChanged: (cur) => `已拦截：PR 有新提交（当前 ${cur}），与按钮绑定的代码不一致，请核对后再批。`,
    errNotOpen: (state) => `未执行：PR 当前状态已是 ${state}。`,
    errNoPat: "Router 尚未配置 OWNER_APPROVAL_PAT，无法代打 owner-approved。",
    errUnauthorized: "无权执行此操作。",
    errBadToken: "回调签名无效，已拒绝。",
    toastStep2: "请核对影响范围，5 分钟内点击确认生效。",
    toastCancelled: "已取消。",
    toastDone: "已完成。",
  },
};

export function resolveLocale(raw) {
  return String(raw || "en").trim().toLowerCase().startsWith("zh") ? "zh" : "en";
}

function hex(buf) {
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

export function constantTimeEqual(a, b) {
  if (typeof a !== "string" || typeof b !== "string" || !a || a.length !== b.length) return false;
  let diff = 0;
  for (let i = 0; i < a.length; i++) diff |= a.charCodeAt(i) ^ b.charCodeAt(i);
  return diff === 0;
}

function clip(text, max = FIELD_MAX) {
  return text.length > max ? text.slice(0, max - 3) + "..." : text;
}

function pick(table, text, locale, fallback) {
  for (const [re, entry] of table) if (re.test(text)) return entry[locale] || entry.en;
  return fallback;
}

function cardField(body, name) {
  const m = body.match(new RegExp(`^- \\*\\*${name}\\*\\*:[ \\t]*([^\\n]+)$`, "m"));
  return m ? clip(m[1].trim()) : "";
}

export function normalizeBotLogin(login) {
  const s = String(login || "").trim().toLowerCase();
  if (!s) return "";
  return s.endsWith("[bot]") ? s : `${s}[bot]`;
}

export function parseDecisionMeta(body) {
  const m = String(body || "").match(/<!--\s*agentops-decision\s+(\{.*?\})\s*-->/);
  if (!m) return null;
  try {
    const obj = JSON.parse(m[1]);
    if (!obj || typeof obj !== "object") return null;
    if (typeof obj.repo !== "string" || !/^[A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+$/.test(obj.repo)) return null;
    if (!Number.isSafeInteger(obj.pr) || obj.pr < 1) return null;
    if (typeof obj.head_sha !== "string" || !/^[0-9a-f]{40}$/.test(obj.head_sha)) return null;
    return { repo: obj.repo, pr: obj.pr, head_sha: obj.head_sha, deploy: Boolean(obj.deploy) };
  } catch {
    return null;
  }
}

export async function signCallback(secret, op, repo, pr, headSha, expSec) {
  const head12 = String(headSha || "").slice(0, 12).toLowerCase();
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const msg = `a2|${op}|${repo}|${pr}|${head12}|${expSec}`;
  const mac = hex(await crypto.subtle.sign("HMAC", key, enc.encode(msg))).slice(0, 16);
  return `a2:${op}:${Number(expSec).toString(36)}:${head12}:${mac}`;
}

export async function verifyCallback(secret, token, repo, pr, headSha, nowSec = Math.floor(Date.now() / 1000)) {
  const parts = String(token || "").split(":");
  if (parts[0] === "a2" && parts.length === 5) {
    const [, op, exp36, head12, mac] = parts;
    if (!/^[aAcChx]$/.test(op) || !/^[0-9a-z]+$/.test(exp36) || !/^[0-9a-f]{12}$/.test(head12) || !/^[0-9a-f]{16}$/.test(mac)) {
      return { ok: false, error: "bad_token" };
    }
    const expSec = parseInt(exp36, 36);
    if (!Number.isSafeInteger(expSec)) return { ok: false, error: "bad_token" };
    const expected = await signCallback(secret, op, repo, pr, head12, expSec);
    if (!constantTimeEqual(token, expected)) return { ok: false, error: "bad_token" };
    if (nowSec > expSec) return { ok: false, error: "expired", op };
    return { ok: true, op, expSec, headRef: head12 };
  }
  if (parts[0] === "a1" && parts.length === 4 && /^[0-9a-f]{40}$/.test(String(headSha || ""))) {
    const [, op, exp36, mac] = parts;
    if (!/^[aAcChx]$/.test(op) || !/^[0-9a-z]+$/.test(exp36) || !/^[0-9a-f]{16}$/.test(mac)) {
      return { ok: false, error: "bad_token" };
    }
    const expSec = parseInt(exp36, 36);
    if (!Number.isSafeInteger(expSec)) return { ok: false, error: "bad_token" };
    const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
    const legacyMac = hex(await crypto.subtle.sign("HMAC", key, enc.encode(`${op}|${repo}|${pr}|${headSha}|${expSec}`))).slice(0, 16);
    if (!constantTimeEqual(mac, legacyMac)) return { ok: false, error: "bad_token" };
    if (nowSec > expSec) return { ok: false, error: "expired", op };
    return { ok: true, op, expSec, headRef: headSha };
  }
  return { ok: false, error: "bad_token" };
}

function cleanBriefPart(text) {
  return String(text || "")
    .replace(/`/g, "")
    .replace(/^\d+\s*[)）.、.]\s*/, "")
    .replace(/^(?:干了什么|行为变更|改动|主要改动|最大风险|敏感边界|风险|建议|建议操作|测试\/回滚|注意|What it does|Change|Biggest risk|Risk|Recommendation|Note)\s*[:：]\s*/i, "")
    .trim();
}

function formatBriefSections(brief, locale) {
  const parts = String(brief || "").split(/[;；]+/).map(cleanBriefPart).filter(Boolean);
  const headers = locale === "zh"
    ? ["📌 干了什么", "⚠️ 最大风险", "💡 建议"]
    : ["📌 What it does", "⚠️ Biggest risk", "💡 Recommendation"];
  if (parts.length >= 2) {
    return parts.slice(0, 3).map((p, i) => `${headers[i]}\n${clip(p, 140)}`);
  }
  return [`${headers[0]}\n${clip(cleanBriefPart(brief), 220)}`];
}

function formatCheckupLine(ci, scope, locale) {
  const bits = [];
  if (ci) {
    if (locale === "zh") {
      const m = ci.match(/(\d+)\s*passed,\s*(\d+)\s*failed/i);
      bits.push(m ? (Number(m[2]) > 0 ? `检查有 ${m[2]} 项未过` : Number(m[1]) > 0 ? "检查全过" : "暂无检查记录") : /no CI/i.test(ci) ? "暂无检查记录" : `检查：${ci}`);
    } else {
      const m = ci.match(/(\d+)\s*passed,\s*(\d+)\s*failed/i);
      bits.push(m ? (Number(m[2]) > 0 ? `${m[2]} check(s) failed` : Number(m[1]) > 0 ? "All checks passed" : "No CI checks") : ci);
    }
  }
  if (scope) {
    const f = scope.match(/^(\d+)\s*file\(s\)/i);
    bits.push(locale === "zh" ? (f ? `改 ${f[1]} 个文件` : scope) : scope);
  }
  if (!bits.length) return "";
  return `${locale === "zh" ? "📎 体检：" : "📎 Checks: "}${bits.join(" · ")}`;
}

export function buildDecisionCardPayload(p, coordinatorLogin = DEFAULT_COORDINATOR_LOGIN, localeRaw = "en", interactive = false) {
  const c = p.comment;
  const issue = p.issue;
  if (p.action !== "created" || !c || !issue) return null;
  const expected = normalizeBotLogin(coordinatorLogin || DEFAULT_COORDINATOR_LOGIN);
  if (normalizeBotLogin(c.user?.login) !== expected || c.user?.type !== "Bot") return null;
  const body = String(c.body || "");
  const head = body.match(/^@\S+ needs a human: (.+?)\.?\s*$/m);
  if (!head) return null;
  const locale = resolveLocale(localeRaw);
  const t = COPY[locale];
  const reason = head[1];
  const mappedReason = pick(REASON_MAP, reason, locale, t.fallbackReason);
  const action = cardField(body, "Action / rollback");
  const repo = p.repository.full_name;
  const shortRepo = repo.split("/").pop() || repo;
  const meta = parseDecisionMeta(body);
  const canApprove = /Add `owner-approved`/i.test(action);
  const indepBrief = cardField(body, "Independent diff brief");
  const authorNote = cardField(body, "Author note") || cardField(body, "Decision summary");
  const checkup = formatCheckupLine(cardField(body, "CI checks"), cardField(body, "Diff scope"), locale);
  const blocks = [
    [
      `🔴 ${t.needOwner} · ${shortRepo} #${issue.number}`,
      `${locale === "zh" ? "原因：" : "Why: "}${mappedReason}${mappedReason === t.fallbackReason ? ` (${clip(reason, 120)})` : ""}`,
    ].join("\n"),
  ];
  if (indepBrief) {
    blocks.push(...formatBriefSections(indepBrief, locale));
  } else {
    const summary = authorNote ? cleanBriefPart(authorNote) : clip(issue.title || "-", 120);
    blocks.push(`${locale === "zh" ? "📌 干了什么" : "📌 Summary"}\n${clip(summary, 180)}`);
  }
  const footer = [];
  if (checkup) footer.push(checkup);
  if (!interactive || !meta || /must merge manually/i.test(action)) {
    footer.push(`${locale === "zh" ? "👉 操作：" : "👉 Next: "}${pick(ACTION_MAP, action, locale, t.fallbackAction)}`);
  }
  if (issue.html_url) footer.push(`🔗 ${issue.html_url}`);
  if (footer.length) blocks.push(footer.join("\n"));
  return {
    text: blocks.join("\n\n"),
    meta: meta || null,
    url: issue.html_url || "",
    canApprove,
    isPr: Boolean(issue.pull_request),
    locale,
  };
}

export async function buildInitialKeyboard(payload, secret, nowSec = Math.floor(Date.now() / 1000)) {
  if (!payload?.isPr || !payload?.meta || !secret) return undefined;
  const { repo, pr, head_sha: headSha } = payload.meta;
  const t = COPY[payload.locale || "en"];
  const exp = nowSec + INITIAL_TTL_SEC;
  const row1 = [];
  if (payload.canApprove) {
    row1.push({ text: t.btnApprove, callback_data: await signCallback(secret, "a", repo, pr, headSha, exp) });
  }
  row1.push({ text: t.btnHold, callback_data: await signCallback(secret, "h", repo, pr, headSha, exp) });
  row1.push({ text: t.btnClose, callback_data: await signCallback(secret, "c", repo, pr, headSha, exp) });
  const rows = [row1];
  if (payload.url) {
    rows.push([{ text: t.btnDiff, url: `${payload.url}/files` }]);
  }
  return { inline_keyboard: rows };
}

export function formatWorkflowAlert(repo, run, localeRaw = "en") {
  const locale = resolveLocale(localeRaw);
  const t = COPY[locale];
  const lines = [
    `⚠️ ${t.wfTitle} · ${repo}`,
    t.wfLine(run.name || "unknown", run.event || "unknown", run.head_branch || "-"),
    t.wfConclusion(run.conclusion || "failure"),
    t.wfNext,
  ];
  if (run.html_url) lines.push(run.html_url);
  return lines.join("\n");
}

function parseMessageTarget(text) {
  const raw = String(text || "");
  const urlPr = raw.match(/https:\/\/github\.com\/([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)\/pull\/(\d+)/);
  const ref = raw.match(/·\s*([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)#(\d+)/);
  const repo = urlPr ? urlPr[1] : ref?.[1];
  const pr = urlPr ? Number(urlPr[2]) : ref ? Number(ref[2]) : 0;
  if (!repo || !pr) return null;
  const head = raw.match(/^Head:\s*([0-9a-f]{40})$/m);
  const urlMatch = raw.match(/https:\/\/github\.com\/[^\s]+/);
  const deploy = /deploy|部署|治理核心|coordinator/i.test(raw);
  return {
    repo,
    pr,
    headSha: head ? head[1] : "",
    url: urlMatch ? urlMatch[0] : `https://github.com/${repo}/pull/${pr}`,
    deploy,
    canApprove: !/must merge manually|手工合并|多轮修复没有进展|no progress|private gate missing|缺少私有自动检查|阻塞原因|Review blockers/i.test(raw),
  };
}

function stripConfirmBanner(text) {
  const raw = String(text || "");
  const m = raw.match(/\n\n⚠️ (?:请二次确认|Confirm )/);
  return m ? raw.slice(0, m.index) : raw;
}

async function tgApi(fetchImpl, token, method, body) {
  const res = await fetchImpl(`${TELEGRAM_API}/bot${token}/${method}`, {
    method: "POST",
    headers: { "content-type": "application/json", "user-agent": UA },
    body: JSON.stringify(body),
  });
  if (!res.ok) throw new Error(`Telegram ${method}: ${res.status}`);
  return res.json();
}

export function resolveOwnerPat(env, repo) {
  const owner = String(repo || "").split("/")[0].trim().toLowerCase();
  const rawMap = String(env?.OWNER_APPROVAL_PATS || "").trim();
  if (owner && rawMap) {
    try {
      const parsed = JSON.parse(rawMap);
      if (parsed && typeof parsed === "object" && !Array.isArray(parsed)) {
        for (const [k, v] of Object.entries(parsed)) {
          if (k.trim().toLowerCase() === owner && typeof v === "string" && v.trim()) {
            return v.trim();
          }
        }
      }
    } catch {
      // Ignore malformed JSON map and fall through to per-owner / default PAT.
    }
  }
  if (owner) {
    const envKey = `OWNER_APPROVAL_PAT_${owner.replace(/[^a-z0-9]/g, "_").toUpperCase()}`;
    const direct = String(env?.[envKey] || "").trim();
    if (direct) return direct;
  }
  return String(env?.OWNER_APPROVAL_PAT || "").trim();
}

async function ghPat(fetchImpl, method, path, pat, body) {
  const res = await fetchImpl(API + path, {
    method,
    headers: {
      authorization: `Bearer ${pat}`,
      accept: "application/vnd.github+json",
      "user-agent": UA,
      "x-github-api-version": "2022-11-28",
      ...(body ? { "content-type": "application/json" } : {}),
    },
    body: body ? JSON.stringify(body) : undefined,
  });
  const text = await res.text();
  let json = null;
  try { json = text ? JSON.parse(text) : null; } catch { json = null; }
  return { status: res.status, ok: res.ok, data: json };
}

export async function handleTelegramWebhook(request, env, fetchImpl = fetch, nowSec = Math.floor(Date.now() / 1000)) {
  const secret = String(env.TELEGRAM_WEBHOOK_SECRET || "").trim();
  const headerSecret = request.headers.get("x-telegram-bot-api-secret-token") || "";
  if (!secret || !constantTimeEqual(secret, headerSecret)) {
    return new Response("unauthorized\n", { status: 401 });
  }
  let update;
  try { update = await request.json(); } catch { return new Response("bad json\n", { status: 400 }); }
  const cb = update?.callback_query;
  if (!cb || !cb.id || !cb.message) return new Response("ok\n", { status: 200 });

  const locale = resolveLocale(env.TELEGRAM_LOCALE);
  const t = COPY[locale];
  const token = String(env.TELEGRAM_BOT_TOKEN || "").trim();
  const allowedChat = String(env.TELEGRAM_CHAT_ID || "").trim();
  const allowedUser = String(env.TELEGRAM_OWNER_USER_ID || "").trim();
  const fromId = String(cb.from?.id ?? "");
  const chatId = String(cb.message.chat?.id ?? "");
  const msgId = cb.message.message_id;

  const answer = (text, showAlert = false) =>
    token ? tgApi(fetchImpl, token, "answerCallbackQuery", { callback_query_id: cb.id, text: clip(text, 190), show_alert: showAlert }) : Promise.resolve();
  const edit = (text, replyMarkup) =>
    token
      ? tgApi(fetchImpl, token, "editMessageText", {
        chat_id: chatId,
        message_id: msgId,
        text,
        disable_web_page_preview: true,
        ...(replyMarkup !== undefined ? { reply_markup: replyMarkup } : {}),
      })
      : Promise.resolve();

  if (!allowedUser || !allowedChat || fromId !== allowedUser || chatId !== allowedChat) {
    await answer(t.errUnauthorized, true);
    return new Response("forbidden\n", { status: 403 });
  }

  const baseText = stripConfirmBanner(cb.message.text || "");
  const target = parseMessageTarget(baseText);
  if (!target) {
    await answer(t.errBadToken, true);
    return new Response("ok\n", { status: 200 });
  }
  const owners = String(env.ALLOWED_OWNERS || "").split(/[\s,]+/).filter(Boolean).map((o) => o.toLowerCase());
  if (!owners.includes(target.repo.split("/")[0].toLowerCase())) {
    await answer(t.errUnauthorized, true);
    return new Response("forbidden\n", { status: 403 });
  }

  const verified = await verifyCallback(secret, cb.data, target.repo, target.pr, target.headSha, nowSec);
  if (!verified.ok) {
    await answer(verified.error === "expired" ? t.errExpired : t.errBadToken, true);
    return new Response("ok\n", { status: 200 });
  }

  const { repo, pr, url, deploy } = target;
  const headRef = verified.headRef || target.headSha;
  if (!headRef) {
    await answer(t.errBadToken, true);
    return new Response("ok\n", { status: 200 });
  }
  const shortSha = headRef.slice(0, 7);
  const ref = `${repo}#${pr}`;

  // Step 1 -> Step 2 confirmation view (原地刷新，5 分钟过期，强绑定 head_sha).
  if (verified.op === "a" || verified.op === "c") {
    const isApprove = verified.op === "a";
    const confirmExp = nowSec + CONFIRM_TTL_SEC;
    const confirmOp = isApprove ? "A" : "C";
    const confirmLines = [
      baseText,
      "",
      isApprove ? t.confirmApproveHeader : t.confirmCloseHeader,
      ...(isApprove && deploy ? [t.confirmDeployWarn] : []),
      isApprove ? t.confirmApproveEffect(ref, shortSha) : t.confirmCloseEffect(ref, shortSha),
    ];
    const kb = {
      inline_keyboard: [
        [
          {
            text: isApprove ? t.btnConfirmApprove(shortSha) : t.btnConfirmClose(shortSha),
            callback_data: await signCallback(secret, confirmOp, repo, pr, headRef, confirmExp),
          },
          { text: t.btnCancel, callback_data: await signCallback(secret, "x", repo, pr, headRef, confirmExp) },
        ],
        ...(url ? [[{ text: t.btnDiff, url: `${url}/files` }]] : []),
      ],
    };
    await edit(confirmLines.join("\n"), kb);
    await answer(t.toastStep2);
    return new Response("ok\n", { status: 200 });
  }

  // Cancel confirmation -> restore initial card and buttons.
  if (verified.op === "x") {
    const kb = await buildInitialKeyboard(
      { isPr: true, meta: { repo, pr, head_sha: headRef }, url, canApprove: target.canApprove, locale },
      secret,
      nowSec,
    );
    await edit(baseText, kb);
    await answer(t.toastCancelled);
    return new Response("ok\n", { status: 200 });
  }

  // Execute action (h = immediate hold; A = confirmed approve; C = confirmed close).
  const pat = resolveOwnerPat(env, repo);
  if (!pat) {
    await answer(t.errNoPat, true);
    return new Response("ok\n", { status: 200 });
  }

  const live = await ghPat(fetchImpl, "GET", `/repos/${repo}/pulls/${pr}`, pat);
  if (!live.ok || !live.data) {
    await answer(`GitHub API error (${live.status})`, true);
    return new Response("ok\n", { status: 200 });
  }
  if (live.data.state !== "open") {
    await edit(`${baseText}\n\n${t.errNotOpen(live.data.state)}`, { inline_keyboard: [] });
    await answer(t.errNotOpen(live.data.state), true);
    return new Response("ok\n", { status: 200 });
  }
  const liveHead = String(live.data.head?.sha || "").toLowerCase();
  const matchesHead = headRef.length === 40 ? liveHead === headRef.toLowerCase() : liveHead.startsWith(headRef.toLowerCase());
  if (!matchesHead) {
    const errText = t.errHeadChanged(liveHead.slice(0, 7) || "unknown");
    await edit(`${baseText}\n\n⚠️ ${errText}`, { inline_keyboard: [] });
    await answer(errText, true);
    return new Response("ok\n", { status: 200 });
  }

  const existingLabels = new Set((live.data.labels || []).map((lb) => lb.name));
  if (verified.op === "h") {
    const res = await ghPat(fetchImpl, "POST", `/repos/${repo}/issues/${pr}/labels`, pat, { labels: ["do-not-merge/hold"] });
    if (!res.ok) {
      await answer(`GitHub API error (${res.status})`, true);
      return new Response("ok\n", { status: 200 });
    }
    await edit(`${baseText}\n\n${t.doneHeld(ref)}`, { inline_keyboard: [] });
    await answer(t.toastDone);
    return new Response("ok\n", { status: 200 });
  }

  if (verified.op === "A") {
    if (existingLabels.has("owner-approved")) {
      await ghPat(fetchImpl, "DELETE", `/repos/${repo}/issues/${pr}/labels/owner-approved`, pat);
    }
    const addRes = await ghPat(fetchImpl, "POST", `/repos/${repo}/issues/${pr}/labels`, pat, { labels: ["owner-approved"] });
    if (!addRes.ok) {
      await answer(`GitHub API error (${addRes.status})`, true);
      return new Response("ok\n", { status: 200 });
    }
    if (existingLabels.has("needs-human")) {
      await ghPat(fetchImpl, "DELETE", `/repos/${repo}/issues/${pr}/labels/needs-human`, pat);
    }
    await edit(`${baseText}\n\n${t.doneApproved(ref, shortSha)}`, { inline_keyboard: [] });
    await answer(t.toastDone);
    return new Response("ok\n", { status: 200 });
  }

  if (verified.op === "C") {
    const closeRes = await ghPat(fetchImpl, "PATCH", `/repos/${repo}/pulls/${pr}`, pat, { state: "closed" });
    if (!closeRes.ok) {
      await answer(`GitHub API error (${closeRes.status})`, true);
      return new Response("ok\n", { status: 200 });
    }
    await edit(`${baseText}\n\n${t.doneClosed(ref, shortSha)}`, { inline_keyboard: [] });
    await answer(t.toastDone);
    return new Response("ok\n", { status: 200 });
  }

  return new Response("ok\n", { status: 200 });
}
