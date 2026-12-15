// Telegram i18n formatting, signed callback tokens, and two-step owner approval handler.
// Pure WebCrypto + fetch; zero external dependencies and no KV storage required.

import { handleBatchCallback } from "./batch.js";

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

const ACTION_MAP = [
  [/must merge manually/i, { en: "Add owner-approved and click Merge on GitHub", zh: "确认后在 GitHub 勾选 owner-approved 并点击合并" }],
  [/Add `owner-approved`/i, { en: "Approve below (2-step) or add owner-approved on GitHub", zh: "点下方按钮（二步确认）或在 GitHub 勾选 owner-approved" }],
  [/Review blockers/i, { en: "Inspect blockers on GitHub, hold, or close the PR", zh: "查看阻塞原因后决定暂缓、指导修复或直接关闭" }],
];

const COPY = {
  en: {
    needOwner: "Action needed",
    needOwnerYellow: "Escalated review",
    tierRedBadge: "🔴 [RED]",
    tierYellowBadge: "🟡 [YELLOW]",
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
    depTitle: "Deploy approval needed",
    depRepo: "Repo",
    depWorkflow: "Workflow",
    depEnv: "Environment",
    depCommit: "Commit",
    depPrs: "Merged PRs",
    depNoPrs: "none linked",
    depActor: "Triggered by",
    depNext: "Next step: Approve or Reject below (2-step) or open the workflow run on GitHub",
    btnApproveDeploy: "✅ Approve deploy",
    btnRejectDeploy: "❌ Reject",
    btnOpenRun: "🔗 View Run",
    btnConfirmApproveDeploy: (shortSha) => `✅ Confirm Approve Deploy (${shortSha})`,
    btnConfirmRejectDeploy: (shortSha) => `❌ Confirm Reject Deploy (${shortSha})`,
    confirmDeployApproveHeader: "⚠️ TWO-STEP CONFIRMATION · APPROVE DEPLOY",
    confirmDeployRejectHeader: "⚠️ TWO-STEP CONFIRMATION · REJECT DEPLOY",
    confirmDeployApproveEffect: (repo, envName, runId, shortSha) =>
      `Confirming will APPROVE environment \`${envName}\` on ${repo} (run #${runId}, commit ${shortSha}). Valid for 5 minutes.`,
    confirmDeployRejectEffect: (repo, envName, runId, shortSha) =>
      `Confirming will REJECT environment \`${envName}\` on ${repo} (run #${runId}, commit ${shortSha}). Valid for 5 minutes.`,
    doneDeployApproved: (repo, envName, runId, shortSha) =>
      `✅ Approved deploy for \`${envName}\` on ${repo} (run #${runId}, ${shortSha}).`,
    doneDeployRejected: (repo, envName, runId, shortSha) =>
      `❌ Rejected deploy for \`${envName}\` on ${repo} (run #${runId}, ${shortSha}).`,
    errDeployNotWaiting: (status) => `No action taken: deployment is no longer waiting (${status}).`,
    errDeployPerm: (status) => `GitHub API error (${status}). Ensure the org PAT has Deployments: Read and write + Actions: Read-only.`,
  },
  zh: {
    needOwner: "需要你批",
    needOwnerYellow: "复核升级",
    tierRedBadge: "🔴 [RED]",
    tierYellowBadge: "🟡 [YELLOW]",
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
    depTitle: "部署环境待你批准",
    depRepo: "仓库",
    depWorkflow: "Workflow",
    depEnv: "目标环境",
    depCommit: "提交",
    depPrs: "包含已合入 PR",
    depNoPrs: "无关联 PR",
    depActor: "触发人",
    depNext: "操作：点下方按钮（二步确认）或在 GitHub 打开本次运行审批",
    btnApproveDeploy: "✅ 批准部署",
    btnRejectDeploy: "❌ 拒绝部署",
    btnOpenRun: "🔗 看运行",
    btnConfirmApproveDeploy: (shortSha) => `✅ 确认批准部署 (${shortSha})`,
    btnConfirmRejectDeploy: (shortSha) => `❌ 确认拒绝部署 (${shortSha})`,
    confirmDeployApproveHeader: "⚠️ 二步确认 · 批准生产环境部署",
    confirmDeployRejectHeader: "⚠️ 二步确认 · 拒绝本次部署",
    confirmDeployApproveEffect: (repo, envName, runId, shortSha) =>
      `确认后将批准 ${repo} 的环境 \`${envName}\`（运行 #${runId}，提交 ${shortSha}）。5 分钟内有效。`,
    confirmDeployRejectEffect: (repo, envName, runId, shortSha) =>
      `确认后将拒绝 ${repo} 的环境 \`${envName}\`（运行 #${runId}，提交 ${shortSha}）。5 分钟内有效。`,
    doneDeployApproved: (repo, envName, runId, shortSha) =>
      `✅ 已批准部署：${repo} 环境 \`${envName}\`（运行 #${runId}，${shortSha}）。`,
    doneDeployRejected: (repo, envName, runId, shortSha) =>
      `❌ 已拒绝部署：${repo} 环境 \`${envName}\`（运行 #${runId}，${shortSha}）。`,
    errDeployNotWaiting: (status) => `未执行：该部署已不再等待审批（当前状态：${status}）。`,
    errDeployPerm: (status) => `GitHub API 返回 ${status}，请确认该组织 PAT 已开启 Deployments: Read and write 与 Actions: Read-only 权限。`,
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

export function clip(text, max = FIELD_MAX) {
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

export async function signDeployCallback(secret, op, repo, runId, envId, headSha, expSec) {
  const head12 = String(headSha || "").slice(0, 12).toLowerCase();
  const key = await crypto.subtle.importKey("raw", enc.encode(secret), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const msg = `d1|${op}|${repo}|${Number(runId)}|${Number(envId)}|${head12}|${Number(expSec)}`;
  const mac = hex(await crypto.subtle.sign("HMAC", key, enc.encode(msg))).slice(0, 16);
  return `d1:${op}:${Number(expSec).toString(36)}:${Number(envId).toString(36)}:${head12}:${mac}`;
}

export async function verifyDeployCallback(secret, token, repo, runId, nowSec = Math.floor(Date.now() / 1000)) {
  const parts = String(token || "").split(":");
  if (parts[0] !== "d1" || parts.length !== 6) return { ok: false, error: "bad_token" };
  const [, op, exp36, env36, head12, mac] = parts;
  if (
    !/^[arARx]$/.test(op)
    || !/^[0-9a-z]+$/.test(exp36)
    || !/^[0-9a-z]+$/.test(env36)
    || !/^[0-9a-f]{12}$/.test(head12)
    || !/^[0-9a-f]{16}$/.test(mac)
  ) {
    return { ok: false, error: "bad_token" };
  }
  const expSec = parseInt(exp36, 36);
  const envId = parseInt(env36, 36);
  if (!Number.isSafeInteger(expSec) || !Number.isSafeInteger(envId) || envId < 1) {
    return { ok: false, error: "bad_token" };
  }
  const expected = await signDeployCallback(secret, op, repo, runId, envId, head12, expSec);
  if (!constantTimeEqual(token, expected)) return { ok: false, error: "bad_token" };
  if (nowSec > expSec) return { ok: false, error: "expired", op };
  return { ok: true, op, expSec, envId, headRef: head12 };
}

export function buildDeployApprovalCardPayload(info, localeRaw = "en", interactive = false) {
  if (!info || !info.repo || !Number.isSafeInteger(Number(info.runId)) || !Number.isSafeInteger(Number(info.envId))) {
    return null;
  }
  const headSha = String(info.headSha || "").trim().toLowerCase();
  if (!/^[0-9a-f]{40}$/.test(headSha)) return null;
  const locale = resolveLocale(localeRaw);
  const t = COPY[locale];
  const repo = String(info.repo);
  const shortRepo = repo.split("/").pop() || repo;
  const runId = Number(info.runId);
  const envId = Number(info.envId);
  const envName = String(info.envName || "protected");
  const workflowName = String(info.workflowName || "Workflow");
  const triggeredBy = String(info.triggeredBy || "unknown");
  const shortSha = headSha.slice(0, 7);
  const commitSubject = clip(String(info.commitSubject || "").split(/\r?\n/)[0].trim(), 90);
  const commitLine = commitSubject ? `${shortSha} (${commitSubject})` : shortSha;
  const prs = Array.isArray(info.mergedPrs) ? info.mergedPrs : [];
  const prSummary = prs.length
    ? prs.slice(0, 5).map((p) => (p.title ? `#${p.number} ${clip(String(p.title).trim(), 55)}` : `#${p.number}`)).join("; ")
      + (prs.length > 5 ? ` (+${prs.length - 5})` : "")
    : t.depNoPrs;
  const runUrl = String(info.runUrl || `https://github.com/${repo}/actions/runs/${runId}`);
  const lines = [
    `🚀 [DEPLOY] ${t.depTitle} · ${shortRepo} #${runId}`,
    `${t.depRepo}: ${repo}`,
    `${t.depWorkflow}: ${clip(workflowName, 100)}`,
    `${t.depEnv}: ${clip(envName, 80)}`,
    `${t.depCommit}: ${commitLine}`,
    `${t.depPrs}: ${clip(prSummary, 220)}`,
    `${t.depActor}: ${clip(triggeredBy, 60)}`,
  ];
  if (!interactive) lines.push(`👉 ${t.depNext}`);
  lines.push(`🔗 ${runUrl}`);
  return {
    text: lines.join("\n"),
    kind: "deploy",
    repo,
    runId,
    envId,
    envName,
    headSha,
    url: runUrl,
    locale,
  };
}

export async function buildDeployInitialKeyboard(payload, secret, nowSec = Math.floor(Date.now() / 1000)) {
  if (!payload || payload.kind !== "deploy" || !secret) return undefined;
  const t = COPY[payload.locale || "en"];
  const exp = nowSec + INITIAL_TTL_SEC;
  const row1 = [
    {
      text: t.btnApproveDeploy,
      callback_data: await signDeployCallback(secret, "a", payload.repo, payload.runId, payload.envId, payload.headSha, exp),
    },
    {
      text: t.btnRejectDeploy,
      callback_data: await signDeployCallback(secret, "r", payload.repo, payload.runId, payload.envId, payload.headSha, exp),
    },
  ];
  const rows = [row1];
  if (payload.url) rows.push([{ text: t.btnOpenRun, url: payload.url }]);
  return { inline_keyboard: rows };
}

function parseDeployMessageTarget(text) {
  const raw = String(text || "");
  const m = raw.match(/https:\/\/github\.com\/([A-Za-z0-9_.-]+\/[A-Za-z0-9_.-]+)\/actions\/runs\/(\d+)/);
  if (!m) return null;
  const repo = m[1];
  const runId = Number(m[2]);
  if (!repo || !Number.isSafeInteger(runId) || runId < 1) return null;
  const envMatch = raw.match(/^(?:Environment|目标环境):\s*(.+)$/m);
  return {
    kind: "deploy",
    repo,
    runId,
    envName: envMatch ? envMatch[1].trim() : "environment",
    url: `https://github.com/${repo}/actions/runs/${runId}`,
  };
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

function formatCheckupLine(ci, scope, locale, withPrefix = true) {
  const bits = [];
  if (ci) {
    if (locale === "zh") {
      const m = ci.match(/(\d+)\s*passed,\s*(\d+)\s*failed/i);
      bits.push(m ? (Number(m[2]) > 0 ? `CI ${m[1]}过/${m[2]}挂` : `CI ${m[1]}过`) : /no CI/i.test(ci) ? "无 CI 记录" : `CI ${ci}`);
    } else {
      bits.push(`CI ${ci}`);
    }
  }
  if (scope) {
    bits.push(locale === "zh" ? `改 ${scope.replace(/\s*file\(s\)/i, " 个文件")}` : scope);
  }
  if (!bits.length) return "";
  if (!withPrefix) return bits.join(" · ");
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
  const canApprove = /Add `owner-approved`/i.test(action);
  const indepBrief = cardField(body, "Independent diff brief");
  const authorNote = cardField(body, "Author note") || cardField(body, "Decision summary");
  const aiReviewField = cardField(body, "AI review");
  const scopeField = cardField(body, "Diff scope");
  const tierBadge = tier === "YELLOW" ? t.tierYellowBadge : t.tierRedBadge;
  const titleText = tier === "YELLOW" ? t.needOwnerYellow : t.needOwner;

  if (locale === "zh") {
    const rawParts = indepBrief ? String(indepBrief).split(/[;；]+/).map((s) => s.trim()).filter(Boolean) : [];
    const whatLine = rawParts[0]
      ? cleanBriefPart(rawParts[0])
      : (authorNote ? cleanBriefPart(authorNote) : clip(issue.title || "-", 120));
    let riskLine = rawParts[1]
      ? cleanBriefPart(rawParts[1])
      : (mappedReason === t.fallbackReason ? clip(reason, 120) : mappedReason);
    if (!/(?:回滚|revert)/i.test(riskLine)) {
      riskLine = `${riskLine.replace(/[。.!！]+$/, "")}（可一键回滚）`;
    }
    const ciScopeLine = formatCheckupLine(ciChecksField, scopeField, "zh", false) || "CI 已通过";
    const cautionLine = extractAiDiffCaution(rawParts[2], aiReviewField);
    const lines = [
      `${tierBadge} ${titleText} · ${repo}#${issue.number}`,
      `改了什么：${clip(whatLine, 120)}`,
      `风险：${clip(riskLine, 120)}`,
      ciScopeLine,
    ];
    if (cautionLine) {
      lines.push(`⚠️ AI提醒：${clip(cautionLine, 120)}`);
    }
    if (issue.html_url) {
      lines.push(`🔗 ${issue.html_url}`);
    }
    return {
      text: lines.join("\n"),
      meta: meta || null,
      tier,
      url: issue.html_url || "",
      canApprove,
      isPr: Boolean(issue.pull_request),
      locale,
    };
  }

  const checkup = formatCheckupLine(ciChecksField, scopeField, locale);
  const blocks = [
    [
      `${tierBadge} ${titleText} · ${shortRepo} #${issue.number}`,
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
  if (!interactive || !canApprove || !meta) {
    footer.push(`${locale === "zh" ? "👉 操作：" : "👉 Next: "}${pick(ACTION_MAP, action, locale, t.fallbackAction)}`);
  }
  if (issue.html_url) footer.push(`🔗 ${issue.html_url}`);
  if (footer.length) blocks.push(footer.join("\n"));
  return {
    text: blocks.join("\n\n"),
    meta: meta || null,
    tier,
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
    canApprove: !/must merge manually|手工合并|多轮修复没有进展|no progress|阻塞原因|Review blockers/i.test(raw),
  };
}

function stripConfirmBanner(text) {
  const raw = String(text || "");
  const m = raw.match(/\n\n⚠️ (?:请二次确认|二步确认|TWO-STEP CONFIRMATION|Confirm )/);
  return m ? raw.slice(0, m.index) : raw;
}

export async function tgApi(fetchImpl, token, method, body) {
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
  if (owner) {
    const envKey = `OWNER_APPROVAL_PAT_${owner.replace(/[^a-z0-9]/g, "_").toUpperCase()}`;
    const direct = String(env?.[envKey] || "").trim();
    if (direct) return direct;
  }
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
      console.error(`OWNER_APPROVAL_PATS JSON parse failed while resolving org=${owner}`);
    }
  }
  return String(env?.OWNER_APPROVAL_PAT || "").trim();
}

const PAT_EXPIRY_WARN_DAYS = 7;

export function evaluatePatExpiries(rawExpiries, nowMs = Date.now(), warnDays = PAT_EXPIRY_WARN_DAYS) {
  const raw = String(rawExpiries || "").trim();
  if (!raw) return [];
  let parsed;
  try {
    parsed = JSON.parse(raw);
  } catch {
    return [{ org: "OWNER_APPROVAL_PAT_EXPIRIES", expiresAt: "invalid-json", daysLeft: -1, expired: true }];
  }
  if (!parsed || typeof parsed !== "object" || Array.isArray(parsed)) return [];
  const alerts = [];
  for (const [org, dateStr] of Object.entries(parsed)) {
    const cleanOrg = String(org || "").trim();
    const cleanDate = String(dateStr || "").trim();
    if (!cleanOrg || !cleanDate) continue;
    const iso = /^\d{4}-\d{2}-\d{2}$/.test(cleanDate) ? `${cleanDate}T00:00:00Z` : cleanDate;
    const expMs = Date.parse(iso);
    if (!Number.isFinite(expMs)) {
      alerts.push({ org: cleanOrg, expiresAt: cleanDate, daysLeft: -1, expired: true });
      continue;
    }
    const daysLeft = Math.ceil((expMs - nowMs) / (24 * 3600 * 1000));
    if (daysLeft <= warnDays) {
      alerts.push({ org: cleanOrg, expiresAt: cleanDate.slice(0, 10), daysLeft, expired: daysLeft <= 0 });
    }
  }
  alerts.sort((a, b) => a.daysLeft - b.daysLeft || a.org.localeCompare(b.org));
  return alerts;
}

export function formatPatExpiryReminder(alerts, localeRaw = "en") {
  if (!Array.isArray(alerts) || !alerts.length) return "";
  const zh = resolveLocale(localeRaw) === "zh";
  const header = zh
    ? "🔑 [提醒] Telegram 一键审批 PAT 即将到期"
    : "🔑 [Reminder] Telegram owner-approval PAT expiring soon";
  const lines = [header, ""];
  for (const item of alerts) {
    if (zh) {
      lines.push(
        item.expired
          ? `- ${item.org}: 已过期或日期无效（${item.expiresAt}），请立即在 GitHub 续签并用 wrangler secret put 更新`
          : `- ${item.org}: 剩余 ${item.daysLeft} 天到期（${item.expiresAt}），请提前续签并用 wrangler secret put OWNER_APPROVAL_PAT_${item.org.replace(/[^A-Za-z0-9]/g, "_").toUpperCase()} 更新`,
      );
    } else {
      lines.push(
        item.expired
          ? `- ${item.org}: EXPIRED/invalid (${item.expiresAt}); rotate fine-grained PAT and run wrangler secret put`
          : `- ${item.org}: expires in ${item.daysLeft} day(s) (${item.expiresAt}); rotate and run wrangler secret put OWNER_APPROVAL_PAT_${item.org.replace(/[^A-Za-z0-9]/g, "_").toUpperCase()}`,
      );
    }
  }
  return lines.join("\n");
}

export async function ghPat(fetchImpl, method, path, pat, body, op = "") {
  const opName = String(op || `${method}_github`).trim();
  let res;
  try {
    res = await fetchImpl(API + path, {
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
  } catch {
    console.error(`ghPat op=${opName} status=0 msg=request failed`);
    return { status: 0, ok: false, data: null };
  }
  let text = "";
  try {
    text = await res.text();
  } catch {
    console.error(`ghPat op=${opName} status=${res.status || 0} msg=response read failed`);
    return { status: res.status || 0, ok: false, data: null };
  }
  let json = null;
  try { json = text ? JSON.parse(text) : null; } catch { json = null; }
  if (!res.ok) {
    console.error(`ghPat op=${opName} status=${res.status} msg=github api error`);
  }
  return { status: res.status, ok: res.ok, data: json };
}

// The single code path that records an Owner approval: ONLY adds `owner-approved`, never merges or removes labels.
// Used by the single-PR card and by every item of a batch approval.
export function addOwnerApprovedLabel(fetchImpl, pat, repo, pr) {
  return ghPat(fetchImpl, "POST", `/repos/${repo}/issues/${pr}/labels`, pat, { labels: ["owner-approved"] }, "pr_add_owner_approved_label");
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
  const owners = String(env.ALLOWED_OWNERS || "").split(/[\s,]+/).filter(Boolean).map((o) => o.toLowerCase());

  // Branch 0: batch approval card callback (`b1:...`); state lives server-side, see batch.js.
  if (String(cb.data || "").startsWith("b1:")) {
    return handleBatchCallback({ cb, env, fetchImpl, nowSec, secret, locale, owners, answer, edit });
  }

  // Branch 1: GitHub Environment deployment approval callback (`d1:...`).
  if (String(cb.data || "").startsWith("d1:")) {
    const depTarget = parseDeployMessageTarget(baseText);
    if (!depTarget) {
      await answer(t.errBadToken, true);
      return new Response("ok\n", { status: 200 });
    }
    if (!owners.includes(depTarget.repo.split("/")[0].toLowerCase())) {
      await answer(t.errUnauthorized, true);
      return new Response("forbidden\n", { status: 403 });
    }
    const verified = await verifyDeployCallback(secret, cb.data, depTarget.repo, depTarget.runId, nowSec);
    if (!verified.ok) {
      await answer(verified.error === "expired" ? t.errExpired : t.errBadToken, true);
      return new Response("ok\n", { status: 200 });
    }
    const { repo, runId, envName, url } = depTarget;
    const { envId, headRef } = verified;
    const shortSha = headRef.slice(0, 7);

    // Step 1 -> Step 2 confirmation (5-minute expiry, bound to repo + runId + envId + head12).
    if (verified.op === "a" || verified.op === "r") {
      const isApprove = verified.op === "a";
      const confirmExp = nowSec + CONFIRM_TTL_SEC;
      const confirmOp = isApprove ? "A" : "R";
      const confirmLines = [
        baseText,
        "",
        isApprove ? t.confirmDeployApproveHeader : t.confirmDeployRejectHeader,
        isApprove
          ? t.confirmDeployApproveEffect(repo, envName, runId, shortSha)
          : t.confirmDeployRejectEffect(repo, envName, runId, shortSha),
      ];
      const kb = {
        inline_keyboard: [
          [
            {
              text: isApprove ? t.btnConfirmApproveDeploy(shortSha) : t.btnConfirmRejectDeploy(shortSha),
              callback_data: await signDeployCallback(secret, confirmOp, repo, runId, envId, headRef, confirmExp),
            },
            {
              text: t.btnCancel,
              callback_data: await signDeployCallback(secret, "x", repo, runId, envId, headRef, confirmExp),
            },
          ],
          ...(url ? [[{ text: t.btnOpenRun, url }]] : []),
        ],
      };
      await edit(confirmLines.join("\n"), kb);
      await answer(t.toastStep2);
      return new Response("ok\n", { status: 200 });
    }

    // Cancel confirmation -> restore initial card and buttons.
    if (verified.op === "x") {
      const kb = await buildDeployInitialKeyboard(
        { kind: "deploy", repo, runId, envId, envName, headSha: headRef, url, locale },
        secret,
        nowSec,
      );
      await edit(baseText, kb);
      await answer(t.toastCancelled);
      return new Response("ok\n", { status: 200 });
    }

    // Step 2 confirmed Approve (`A`) or Reject (`R`).
    const pat = resolveOwnerPat(env, repo);
    if (!pat) {
      const ownerKey = String(repo || "").split("/")[0].replace(/[^A-Za-z0-9]/g, "_").toUpperCase();
      console.error(`telegram deploy approve missing PAT for org=${ownerKey || "UNKNOWN"}`);
      await answer(`${t.errNoPat} (OWNER_APPROVAL_PAT_${ownerKey || "ORG"})`, true);
      return new Response("ok\n", { status: 200 });
    }

    const liveRun = await ghPat(fetchImpl, "GET", `/repos/${repo}/actions/runs/${runId}`, pat, undefined, "deploy_get_run");
    if (!liveRun.ok || !liveRun.data) {
      await answer(liveRun.status === 403 || liveRun.status === 404 ? t.errDeployPerm(liveRun.status) : `GitHub API error (${liveRun.status})`, true);
      return new Response("ok\n", { status: 200 });
    }
    const runStatus = String(liveRun.data.status || "").toLowerCase();
    const runConclusion = String(liveRun.data.conclusion || "").toLowerCase();
    if (runStatus === "completed" || runStatus === "cancelled" || runConclusion === "cancelled") {
      const stateLabel = runConclusion || runStatus || "completed";
      await edit(`${baseText}\n\n${t.errDeployNotWaiting(stateLabel)}`, { inline_keyboard: [] });
      await answer(t.errDeployNotWaiting(stateLabel), true);
      return new Response("ok\n", { status: 200 });
    }
    const liveHead = String(liveRun.data.head_sha || "").toLowerCase();
    if (!liveHead || !liveHead.startsWith(headRef.toLowerCase())) {
      const errText = t.errHeadChanged(liveHead.slice(0, 7) || "unknown");
      await edit(`${baseText}\n\n⚠️ ${errText}`, { inline_keyboard: [] });
      await answer(errText, true);
      return new Response("ok\n", { status: 200 });
    }

    const livePending = await ghPat(fetchImpl, "GET", `/repos/${repo}/actions/runs/${runId}/pending_deployments`, pat, undefined, "deploy_get_pending_deployments");
    if (!livePending.ok || !Array.isArray(livePending.data)) {
      await answer(livePending.status === 403 || livePending.status === 404 ? t.errDeployPerm(livePending.status) : `GitHub API error (${livePending.status})`, true);
      return new Response("ok\n", { status: 200 });
    }
    const stillPending = livePending.data.some((d) => Number(d?.environment?.id) === envId);
    if (!stillPending) {
      await edit(`${baseText}\n\n${t.errDeployNotWaiting("already reviewed")}`, { inline_keyboard: [] });
      await answer(t.errDeployNotWaiting("already reviewed"), true);
      return new Response("ok\n", { status: 200 });
    }

    const state = verified.op === "A" ? "approved" : "rejected";
    const comment = verified.op === "A"
      ? `Approved via Telegram by Owner (head ${shortSha})`
      : `Rejected via Telegram by Owner (head ${shortSha})`;
    const reviewRes = await ghPat(
      fetchImpl,
      "POST",
      `/repos/${repo}/actions/runs/${runId}/pending_deployments`,
      pat,
      { environment_ids: [envId], state, comment },
      "deploy_review_pending_deployments",
    );
    if (!reviewRes.ok) {
      await answer(reviewRes.status === 403 || reviewRes.status === 404 ? t.errDeployPerm(reviewRes.status) : `GitHub API error (${reviewRes.status})`, true);
      return new Response("ok\n", { status: 200 });
    }
    const doneText = verified.op === "A"
      ? t.doneDeployApproved(repo, envName, runId, shortSha)
      : t.doneDeployRejected(repo, envName, runId, shortSha);
    await edit(`${baseText}\n\n${doneText}`, { inline_keyboard: [] });
    await answer(t.toastDone);
    return new Response("ok\n", { status: 200 });
  }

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

  if (verified.op === "h") {
    const res = await ghPat(fetchImpl, "POST", `/repos/${repo}/issues/${pr}/labels`, pat, { labels: ["do-not-merge/hold"] }, "pr_add_hold_label");
    if (!res.ok) {
      await answer(`GitHub API error (${res.status})`, true);
      return new Response("ok\n", { status: 200 });
    }
    await edit(`${baseText}\n\n${t.doneHeld(ref)}`, { inline_keyboard: [] });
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
    await edit(`${baseText}\n\n${t.doneApproved(ref, shortSha)}`, { inline_keyboard: [] });
    await answer(t.toastDone);
    return new Response("ok\n", { status: 200 });
  }

  if (verified.op === "C") {
    const closeRes = await ghPat(fetchImpl, "PATCH", `/repos/${repo}/pulls/${pr}`, pat, { state: "closed" }, "pr_close");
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
