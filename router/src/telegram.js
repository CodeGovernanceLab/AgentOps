// Telegram i18n formatting, signed callback tokens, and two-step owner approval handler.

import { closedText, withStatus } from "./pr_state.js";
import { handleBatchCallback } from "./batch.js";
import { handleDeployCallback } from "./deploy_events.js";
import { addOwnerApprovedLabel, callbackMethods, clip, constantTimeEqual, ghPat, resolveLocale, resolveOwnerPat } from "./telegram_api.js";
export * from "./telegram_api.js";
export { buildDeployApprovalCardPayload, buildDeployInitialKeyboard, signDeployCallback, verifyDeployCallback } from "./deploy_card.js";
import { handleOwnerCallback } from "./owner_cards.js";
import { hex, callbackMac } from "./signature.js";
const enc = new TextEncoder();

const DEFAULT_COORDINATOR_LOGIN = "cgl-agent-coordinator[bot]";
const INITIAL_TTL_SEC = 72 * 3600;
const CONFIRM_TTL_SEC = 5 * 60;

const REASON_MAP = [
  [/changes the coordinator itself/i, { en: "Modifies Autoland coordinator itself (core governance)", zh: "改动了 Autoland 自身（治理核心）" }],
  [/upgraded PR to RED/i, { en: "Independent AI reviewer upgraded this PR to RED", zh: "独立 AI 审查将其升级为 RED 高危" }],
  [/YELLOW AI reviewers disagreed/i, { en: "Two independent AI reviewers disagreed on YELLOW change", zh: "两家独立 AI 审查意见不一致，升级由你决定" }],
  [/YELLOW AI reviewer reported HIGH|YELLOW review previously escalated/i, { en: "AI reviewer reported HIGH/blocking finding on YELLOW change", zh: "YELLOW 变更检出高危/阻塞问题（不循环返工）" }],
  [/YELLOW daily review cap reached/i, { en: "YELLOW daily AI review cap reached; escalated without retry", zh: "YELLOW 每日 AI 复核上限已达，已直接升级由你决定" }],
  [/YELLOW monthly review budget ceiling reached/i, { en: "YELLOW monthly AI review budget ceiling reached; escalated without retry", zh: "YELLOW 月度 AI 复核预算上限已达，已直接升级由你决定" }],
  [/YELLOW change needs 2 independent|YELLOW AI reviewer timed out/i, { en: "YELLOW change lacks 2 independent cross-vendor AI approvals", zh: "YELLOW 变更未凑齐两家独立 AI 通过回执" }],
  [/funds-path deny-list|funds\/trading|live switch|trading limit|risk tier|approval\/(?:frozen|policy-override)/i, { en: "Touches money, trading, live switches, limits, approval files, or funds-path deny-list without supervision proof", zh: "涉及资金/交易（实盘开关、限额、审批文件、风险档或缺少受控证明的资金路径改动）" }],
  [/merging this repository deploys|production deploy/i, { en: "Touches production deployment or triggers deploy on merge", zh: "涉及生产部署或合并后直接触发部署" }],
  [/secrets\/IAM|OIDC/i, { en: "Touches secrets, IAM, auth, or permissions", zh: "涉及密钥、IAM 或权限认证边界" }],
  [/loosens (?:governance|CODEOWNERS|security|test|safety)|deletes or renames (?:workflow|governance)/i, { en: "Loosens or removes a safety or governance rule", zh: "放宽或移除了安全/治理规则" }],
  [/uncertain classification/i, { en: "Classification uncertain (defaulted to RED)", zh: "分类存在不确定性（默认按 RED 处理）" }],
  [/changes owner paths|changes governance code/i, { en: "Touches protected trust-root / governance paths", zh: "改动了受保护路径（治理规则 / 权限 / 认证等）" }],
  [/GitHub refused the merge with 403|must merge manually/i, { en: "GitHub refused automated merge (manual merge needed)", zh: "GitHub 拒绝了自动合并（需手工合并）" }],
  [/\.github\/workflows|workflow `/i, { en: "Modifies workflow beyond trusted SHA/version pin bumps", zh: "改动了 workflow（超出可信版本固定范围）" }],
  [/risk-gate/i, { en: "Risk gate requires explicit owner approval", zh: "风险门禁要求你明确批准" }],
  [/no progress/i, { en: "Agent fix loop made no progress", zh: "AI 多轮修复没有进展，需要你介入" }],
  [/waiting too long/i, { en: "Timed out waiting for required checks or review", zh: "等待超时" }],
  [/Dependabot/i, { en: "Dependabot update requires owner decision", zh: "Dependabot 更新需要你决定" }],
];

const COPY = {
  en: {
    tierRedBadge: "🔴 [RED]",
    tierYellowBadge: "🟡 [YELLOW]",
    wfTitle: "Production runtime failure",
    wfRecoveryTitle: "Runtime recovered",
    wfLine: (name, ev, branch) => `Workflow: ${name} (event: ${ev}, branch: ${branch})`,
    wfConclusion: (c, streak = 1) => `Conclusion: ${c}${streak >= 2 ? ` (${streak} consecutive failures)` : ""}`,
    wfRecoveryLine: (prior = 1) => `Recovered after ${prior} consecutive failure(s).`,
    wfNext: "Next step: Affects production runtime or live ops; inspect logs to verify or roll back",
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
    confirmApproveEffect: (ref, shortSha) => `Confirming will add \`owner-approved\` to ${ref} at head ${shortSha} for Autoland (valid for 5 minutes).`,
    confirmCloseEffect: (ref, shortSha) => `Confirming will close ${ref} (head ${shortSha}) without merging (valid for 5 minutes).`,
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
    tierRedBadge: "🔴 [RED]",
    tierYellowBadge: "🟡 [YELLOW]",
    wfTitle: "生产运行告警",
    wfRecoveryTitle: "运行已恢复",
    wfLine: (name, ev, branch) => `Workflow: ${name}（触发: ${ev}，分支: ${branch}）`,
    wfConclusion: (c, streak = 1) => `结论: ${c}${streak >= 2 ? `（连续失败 ${streak} 次）` : ""}`,
    wfRecoveryLine: (prior = 1) => `此前连续失败 ${prior} 次，现已恢复正常。`,
    wfNext: "你要做: 涉及生产运行、实盘或关键守护，请打开日志确认是否需要介入或回滚",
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
    confirmApproveEffect: (ref, shortSha) => `确认后将给 ${ref}（精确提交 ${shortSha}）打上 owner-approved，Autoland 随后自动合并（5 分钟内有效）。`,
    confirmCloseEffect: (ref, shortSha) => `确认后将直接关闭 ${ref}（提交 ${shortSha}），不会合入代码（5 分钟内有效）。`,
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

export function normalizeTier(raw) {
  const s = String(raw || "").trim().toUpperCase();
  if (s === "RED" || s === "YELLOW" || s === "GREEN") return s;
  return "RED";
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
    const tier = obj.tier !== undefined ? normalizeTier(obj.tier) : "RED";
    const urgency = obj.urgency === "daily_digest" ? "daily_digest" : "immediate";
    const ciPassed = obj.ci_passed === false ? false : true;
    return { repo: obj.repo, pr: obj.pr, head_sha: obj.head_sha, deploy: Boolean(obj.deploy), tier, urgency, ci_passed: ciPassed };
  } catch {
    return null;
  }
}

export async function signCallback(secret, op, repo, pr, headSha, expSec) {
  const head12 = String(headSha || "").slice(0, 12).toLowerCase();
  const mac = await callbackMac(secret, `a2|${op}|${repo}|${pr}|${head12}|${expSec}`);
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
  return verifyLegacyCallback(secret, parts, repo, pr, headSha, nowSec);
}

async function verifyLegacyCallback(secret, parts, repo, pr, headSha, nowSec) {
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
    .replace(/^(?:\d+[)）.、]\s*)?(?:改了什么|干了什么|行为变更|改动|主要改动|最大风险|敏感边界|风险|建议|建议操作|测试\/回滚|问题|缺陷|注意|What it does|Change|Biggest risk|Risk|Recommendation|Caution|Bug|Note)\s*[:：]\s*/i, "")
    .trim();
}

const CI_OR_GATE_NOISE_RE = /(?:(?:\bCI\b|检查|跑完|全绿|挂了|失败|未过|待跑|\bpending\b|\bwaiting\b)|risk[- ]?gate|owner[- ]?approved|审批门禁|人工审批|等待审批|暂未通过|需要批准)/i;
const GENERIC_ADVICE_ONLY_RE = /^(?:可以批准|建议批准|可批准|无明显问题|未发现(?:明显)?问题|暂无问题|建议合并|可以合并|建议先暂缓|先暂缓|建议关闭|approve|looks good|no issues?|lgtm)(?:[，,。.！!：:]|$)/i;
const CONCRETE_DIFF_PROBLEM_RE = /(?:漏洞|缺陷|逻辑错|越权|泄露|死循环|竞态|覆盖|丢失|崩溃|绕过|误删|异常|未校验|缺少校验|硬编码|破坏|冲突|错配|bug|leak|bypass|race|corrupt|crash|missing check|wrong|broken|inject)/i;

function extractAiDiffCaution(rawThirdPart, aiReviewField = "") {
  const raw = String(rawThirdPart || "").trim();
  const explicitPrefix = /^(?:\d+[)）.、]\s*)?(?:问题|缺陷|风险缺陷|注意|caution|bug)\s*[:：]/i.test(raw);
  const cleaned = cleanBriefPart(raw);
  if (cleaned && !CI_OR_GATE_NOISE_RE.test(cleaned)) {
    if (explicitPrefix && !GENERIC_ADVICE_ONLY_RE.test(cleaned)) {
      return cleaned;
    }
    if (CONCRETE_DIFF_PROBLEM_RE.test(cleaned) && !GENERIC_ADVICE_ONLY_RE.test(cleaned)) {
      return cleaned;
    }
  }
  const m = String(aiReviewField || "").match(/\b([1-9]\d*)\s*blocking finding/i);
  if (m) {
    return `AI 审查检出 ${m[1]} 处阻塞问题`;
  }
  return "";
}

function sentence(text) {
  const first = cleanBriefPart(text).replace(/\s+/g, " ").split(/[。！？；;]|[.!?](?:\s|$)/, 1)[0];
  return first.length > 140 ? first.slice(0, 139) + "…" : first;
}

function worstCase(reason, locale, deploy) {
  const zh = locale === "zh";
  if (deploy) return zh ? "合并可能直接触发生产部署" : "Merging could deploy this change to production";
  if (/governance|owner paths|coordinator itself/i.test(reason)) {
    return zh ? "错误的规则可能放行未经审批的改动" : "Incorrect rules could allow unreviewed changes to merge";
  }
  if (/secrets|IAM|OIDC/i.test(reason)) {
    return zh ? "错误的权限可能暴露密钥" : "Incorrect permissions could expose secrets";
  }
  if (/yellow|reviewer/i.test(reason)) {
    return zh ? "审查未解决的问题可能随代码合入" : "Unresolved review findings could reach the default branch";
  }
  return pick(REASON_MAP, reason, locale, sentence(reason) || (zh ? "影响尚未确定" : "Impact is uncertain"));
}

function decisionSummary(brief, title, review, reason, locale, deploy) {
  const zh = locale === "zh";
  const parts = String(brief || "").split(/[;；]+/);
  const summary = sentence(parts[0]) || sentence(title) || (zh ? "请查看代码差异" : "See the PR diff");
  const caution = extractAiDiffCaution(parts[2], review);
  const risk = sentence(caution || parts[1]) || worstCase(reason, locale, deploy);
  return { summary, risk };
}

function decisionAction(zh, manual, canApprove, buttons) {
  let next = zh ? "请在 GitHub 查看阻塞原因" : "Review blockers on GitHub";
  if (manual) next = zh ? "请在 GitHub 手工合并" : "You must merge manually on GitHub";
  else if (canApprove && buttons) next = zh ? "请核对差异后选择批准、暂缓或关闭" : "Review the diff and approve, hold or close";
  else if (canApprove) next = zh ? "请核对后在 GitHub 添加 owner-approved" : "Review and add owner-approved on GitHub";
  return next;
}

export function decisionCard({ meta, tier, repo, pr, url, title, reason, brief, review, manual, canApprove, isPr, locale, interactive }) {
  const zh = locale === "zh";
  const badge = tier === "YELLOW" ? COPY[locale].tierYellowBadge : COPY[locale].tierRedBadge;
  const { summary, risk } = decisionSummary(brief, title, review, reason, locale, meta?.deploy);
  const buttons = interactive && meta && isPr;
  const next = decisionAction(zh, manual, canApprove, buttons);
  const ref = badge + " · " + repo + "#" + pr;
  const lines = zh ? [
    ref + " · 改了什么：" + summary + "。",
    "最坏情况：" + risk + "。",
    "请你决定：" + next + "。",
  ] : [
    ref + " · What changed: " + summary + ".",
    "Worst case: " + risk + ".",
    "Your action: " + next + ".",
  ];
  if (meta?.deploy) lines[1] += zh ? "（涉及部署）" : " (deployment)";
  if (!buttons && url) lines[2] += " " + url;
  return { text: lines.join("\n"), summary, risk, meta, tier, url, canApprove, isPr, locale };
}

function immediateTier(body, meta) {
  const rawTierField = cardField(body, "Notification tier");
  const tier = rawTierField ? normalizeTier(rawTierField.split(/\s+/)[0]) : (meta?.tier ? normalizeTier(meta.tier) : "RED");
  // Strict Owner rule: immediate Telegram cards are ONLY for RED-immediate with green CI.
  // GREEN goes to weekly report only; YELLOW escalations and non-urgent RED batch into the ONE daily digest.
  if (tier !== "RED") return null;
  if (meta?.urgency === "daily_digest") return null;
  if (meta?.ci_passed === false) return null;
  const ciChecksField = cardField(body, "CI checks");
  if (ciChecksField && (/\b[1-9]\d*\s*failed\b/i.test(ciChecksField) || /\b(?:pending|waiting)\b/i.test(ciChecksField))) {
    return null;
  }
  return tier;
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
  const reason = head[1];
  if (/^(no progress|waiting on CI)\b/i.test(reason)) return null;
  return decisionPayload(p, body, locale, reason, interactive);
}

function decisionPayload(p, body, locale, reason, interactive) {
  const issue = p.issue;
  const action = cardField(body, "Action / rollback");
  const repo = p.repository.full_name;
  const meta = parseDecisionMeta(body);
  const tier = immediateTier(body, meta);
  if (!tier) return null;
  const canApprove = /Add `owner-approved`/i.test(action);
  const indepBrief = cardField(body, "Independent diff brief");
  const authorNote = cardField(body, "Author note") || cardField(body, "Decision summary");
  if (meta && (meta.repo !== repo || meta.pr !== issue.number)) return null;
  return decisionCard({
    meta, tier, repo, pr: issue.number, url: issue.html_url || "", title: authorNote || issue.title,
    reason, brief: indepBrief, review: cardField(body, "AI review"), manual: /must merge manually/i.test(action),
    canApprove, isPr: Boolean(issue.pull_request), locale, interactive,
  });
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

export function formatWorkflowAlert(repo, run, localeRaw = "en", info = {}) {
  const locale = resolveLocale(localeRaw);
  const t = COPY[locale];
  const streak = Number(info?.consecutiveFailures || 1);
  const lines = [
    `⚠️ ${t.wfTitle} · ${repo}`,
    t.wfLine(run.name || "unknown", run.event || "unknown", run.head_branch || "-"),
    t.wfConclusion(run.conclusion || "failure", streak),
    t.wfNext,
  ];
  if (run.html_url) lines.push(run.html_url);
  return lines.join("\n");
}

export function formatWorkflowRecovery(repo, run, localeRaw = "en", info = {}) {
  const locale = resolveLocale(localeRaw);
  const t = COPY[locale];
  const prior = Number(info?.priorFailures || 1);
  const lines = [
    `✅ ${t.wfRecoveryTitle} · ${repo}`,
    t.wfLine(run.name || "unknown", run.event || "unknown", run.head_branch || "-"),
    t.wfRecoveryLine(prior),
  ];
  if (run.html_url) lines.push(run.html_url);
  return lines.join("\n");
}

function parseMessageTarget(text) {
  const raw = String(text || "");
  const urlPr = raw.match(/https:\/\/github\.com\/([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)\/pull\/(\d+)/);
  const ref = raw.match(/·\s*([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)#(\d+)/);
  const repo = ref?.[1] || urlPr?.[1];
  const pr = Number(ref?.[2] || urlPr?.[2]);
  if (!repo || !pr) return null;
  const head = raw.match(/^Head:\s*([0-9a-f]{40})$/m);
  const deploy = /deploy|部署|治理核心|coordinator/i.test(raw);
  return {
    repo,
    pr,
    headSha: head ? head[1] : "",
    url: `https://github.com/${repo}/pull/${pr}`,
    deploy,
    canApprove: !/must merge manually|手工合并|多轮修复没有进展|no progress|阻塞原因|Review blockers/i.test(raw),
  };
}

function stripConfirmBanner(text) {
  const raw = String(text || "");
  const m = raw.match(/(?:\n\n| · )⚠️ (?:请二次确认|二步确认|TWO-STEP CONFIRMATION|Confirm )/);
  return m ? raw.slice(0, m.index) : raw;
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

  return routeCallback({ cb, env, fetchImpl, nowSec, secret });
}

function ownerMatches(env, cb, chatId) {
  const allowedChat = String(env.TELEGRAM_CHAT_ID || "").trim();
  const allowedUser = String(env.TELEGRAM_OWNER_USER_ID || "").trim();
  const fromId = String(cb.from?.id ?? "");
  return allowedUser && allowedChat && fromId === allowedUser && chatId === allowedChat;
}

async function routeCallback({ cb, env, fetchImpl, nowSec, secret }) {
  const locale = resolveLocale(env.TELEGRAM_LOCALE);
  const t = COPY[locale];
  const { chatId, answer, edit } = callbackMethods(cb, env, fetchImpl);
  if (!ownerMatches(env, cb, chatId)) {
    await answer(t.errUnauthorized, true);
    return new Response("forbidden\n", { status: 403 });
  }

  const baseText = stripConfirmBanner(cb.message.text || "");
  const owners = String(env.ALLOWED_OWNERS || "").split(/[\s,]+/).filter(Boolean).map((o) => o.toLowerCase());

  if (String(cb.data || "").startsWith("p1:")) {
    return handleOwnerCallback({ cb, env, fetchImpl, nowSec, secret, locale, owners, answer, edit, t, chatId });
  }

  // Branch 0: batch approval card callback (`b1:...`); state lives server-side, see batch.js.
  if (String(cb.data || "").startsWith("b1:")) {
    return handleBatchCallback({ cb, env, fetchImpl, nowSec, secret, locale, owners, answer, edit });
  }

  // Branch 1: GitHub Environment deployment approval callback (`d1:...`).
  if (String(cb.data || "").startsWith("d1:")) {
    return handleDeployCallback({ cb, env, fetchImpl, nowSec, secret, locale, owners, answer, t });
  }
  return handlePrCallback({ cb, env, fetchImpl, nowSec, secret, locale, owners, answer, edit, t, baseText });
}

async function handlePrCallback(ctx) {
  const { cb, nowSec, secret, owners, answer, t, baseText } = ctx;
  const target = parseMessageTarget(baseText);
  if (!target) {
    await answer(t.errBadToken, true);
    return new Response("ok\n", { status: 200 });
  }
  if (!owners.includes(target.repo.split("/")[0].toLowerCase())) {
    await answer(t.errUnauthorized, true);
    return new Response("forbidden\n", { status: 403 });
  }

  const verified = await verifyCallback(secret, cb.data, target.repo, target.pr, target.headSha, nowSec);
  if (!verified.ok) {
    await answer(verified.error === "expired" ? t.errExpired : t.errBadToken, true);
    return new Response("ok\n", { status: 200 });
  }

  const headRef = verified.headRef || target.headSha;
  if (!headRef) {
    await answer(t.errBadToken, true);
    return new Response("ok\n", { status: 200 });
  }
  return validatePr({ ...ctx, target, verified, headRef });
}

async function validatePr(ctx) {
  const { target: { repo, pr }, headRef, env, fetchImpl, answer, edit, t, baseText } = ctx;
  // Even the first tap can arrive after a merge or close.
  const pat = resolveOwnerPat(env, repo);
  if (!pat) {
    const ownerKey = String(repo || "").split("/")[0].replace(/[^A-Za-z0-9]/g, "_").toUpperCase();
    console.error(`telegram approve missing PAT for org=${ownerKey || "UNKNOWN"}`);
    await answer(`${t.errNoPat} (OWNER_APPROVAL_PAT_${ownerKey || "ORG"})`, true);
    return new Response("ok\n", { status: 200 });
  }

  const live = await ghPat(fetchImpl, "GET", `/repos/${repo}/pulls/${pr}`, pat, undefined, "pr_get");
  if (!live.ok || !live.data) {
    await answer(`GitHub API error (${live.status})`, true);
    return new Response("ok\n", { status: 200 });
  }
  const closed = closedText(live.data);
  if (closed) {
    await answer(closed, true);
    await edit(withStatus(baseText, closed), { inline_keyboard: [] }).catch(() => {});
    return new Response("ok\n", { status: 200 });
  }
  if (live.data.state !== "open") {
    await answer(t.errNotOpen(live.data.state), true);
    return new Response("ok\n", { status: 200 });
  }
  const liveHead = String(live.data.head?.sha || "").toLowerCase();
  const matchesHead = headRef.length === 40 ? liveHead === headRef.toLowerCase() : liveHead.startsWith(headRef.toLowerCase());
  if (!matchesHead) {
    const errText = t.errHeadChanged(liveHead.slice(0, 7) || "unknown");
    await edit(withStatus(baseText, errText), { inline_keyboard: [] });
    await answer(errText, true);
    return new Response("ok\n", { status: 200 });
  }

  return applyPrAction({ ...ctx, pat });
}

async function applyPrAction(ctx) {
  const { verified, target, headRef, nowSec, secret, locale, answer, edit, t, baseText } = ctx;
  const { repo, pr, url, deploy } = target;
  const shortSha = headRef.slice(0, 7);
  const ref = `${repo}#${pr}`;

  // Step 1 -> Step 2 confirmation view (原地刷新，5 分钟过期，强绑定 head_sha).
  if (verified.op === "a" || verified.op === "c") {
    const isApprove = verified.op === "a";
    const confirmExp = nowSec + CONFIRM_TTL_SEC;
    const confirmOp = isApprove ? "A" : "C";
    const confirmLines = [
      baseText,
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
    await edit(confirmLines.join(" · "), kb);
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

  return writePrAction(ctx, ref, shortSha);
}

async function writePrAction(ctx, ref, shortSha) {
  const { verified, target: { repo, pr }, fetchImpl, pat, answer, edit, t, baseText } = ctx;
  if (verified.op === "h") {
    const res = await ghPat(fetchImpl, "POST", `/repos/${repo}/issues/${pr}/labels`, pat, { labels: ["do-not-merge/hold"] }, "pr_add_hold_label");
    if (!res.ok) {
      await answer(`GitHub API error (${res.status})`, true);
      return new Response("ok\n", { status: 200 });
    }
    await edit(withStatus(baseText, t.doneHeld(ref)), { inline_keyboard: [] });
    await answer(t.toastDone);
    return new Response("ok\n", { status: 200 });
  }

  // Approve ONLY adds `owner-approved` and NEVER merges or removes labels.
  if (verified.op === "A") {
    const addRes = await addOwnerApprovedLabel(fetchImpl, pat, repo, pr);
    if (!addRes.ok) {
      await answer(`GitHub API error (${addRes.status})`, true);
      return new Response("ok\n", { status: 200 });
    }
    await edit(withStatus(baseText, t.doneApproved(ref, shortSha)), { inline_keyboard: [] });
    await answer(t.toastDone);
    return new Response("ok\n", { status: 200 });
  }

  if (verified.op === "C") {
    const closeRes = await ghPat(fetchImpl, "PATCH", `/repos/${repo}/pulls/${pr}`, pat, { state: "closed" }, "pr_close");
    if (!closeRes.ok) {
      await answer(`GitHub API error (${closeRes.status})`, true);
      return new Response("ok\n", { status: 200 });
    }
    await edit(withStatus(baseText, t.doneClosed(ref, shortSha)), { inline_keyboard: [] });
    await answer(t.toastDone);
    return new Response("ok\n", { status: 200 });
  }

  return new Response("ok\n", { status: 200 });
}
