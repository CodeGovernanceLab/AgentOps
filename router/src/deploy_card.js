import { hex } from "./signature.js";
import { constantTimeEqual, resolveLocale, displayLine } from "./telegram_api.js";

const enc = new TextEncoder();
export const INITIAL_TTL_SEC = 72 * 3600;
export const CONFIRM_TTL_SEC = 5 * 60;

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
  if (nowSec > expSec) return { ok: false, error: "expired", op, expSec, envId, headRef: head12 };
  return { ok: true, op, expSec, envId, headRef: head12 };
}

const LABELS = new Map([
  ["runtime-strategy-switch-deploy-approval", { zh: "控制台部署", en: "Console deploy" }],
]);

const COPY = {
  zh: {
    waiting: "🚀 部署待批", approved: "✅ 已批准，部署中", rejected: "❌ 已拒绝部署",
    resolved: "✅ 已处理，无需操作",
    success: "✅ 部署成功", failure: "❌ 部署失败", cancelled: "⚠️ 部署已取消",
    a: "✅ 批准", r: "❌ 拒绝", A: "✅ 确认批准", R: "❌ 确认拒绝", x: "取消",
    confirmApprove: "⚠️ 确认批准部署？", confirmReject: "⚠️ 确认拒绝部署？",
    link: "运行链接", noPrs: "关联：无 PR", count: n => `关联：${n} 个 PR`,
  },
  en: {
    waiting: "🚀 Deploy approval", approved: "✅ Approved, deploying", rejected: "❌ Deployment rejected",
    resolved: "✅ Handled, nothing to do",
    success: "✅ Deployment succeeded", failure: "❌ Deployment failed", cancelled: "⚠️ Deployment cancelled",
    a: "✅ Approve", r: "❌ Reject", A: "✅ Confirm approval", R: "❌ Confirm rejection", x: "Cancel",
    confirmApprove: "⚠️ Approve deployment?", confirmReject: "⚠️ Reject deployment?",
    link: "View run", noPrs: "Linked PRs: None", count: n => `Linked PRs: ${n}`,
  },
};

function prLine(prs, locale, name) {
  const t = COPY[locale];
  const numbers = prs.map(p => Number(p.number)).filter(n => Number.isSafeInteger(n) && n > 0);
  if (!numbers.length) return t.noPrs;
  const lines = [t.count(numbers.length), ...numbers.slice(0, 8).map(n => `· ${name} #${n}`)];
  if (numbers.length > 8) lines.push(locale === "zh" ? `另 ${numbers.length - 8} 个` : `+${numbers.length - 8} more`);
  return lines.join("\n");
}

export function renderDeployCard(card, state = "waiting", job = "") {
  const { repo, locale, envName, headSha, summary, url } = card;
  const t = COPY[locale];
  const label = LABELS.get(envName)?.[locale] || displayLine(envName, 48);
  const lines = [`${t[state]} · ${repo.split("/").pop()}`, label, "", summary];
  if (state === "failure" && job) lines.push((locale === "zh" ? "失败步骤：" : "Failed job: ") + displayLine(job, 36));
  if (state === "approved" || state === "confirmApprove") {
    lines.push((locale === "zh" ? "版本：部署提交" : "Version: Deploy commit") + " · " + headSha.slice(0, 7));
  }
  lines.push(t.link);
  const text = lines.join("\n");
  // Telegram's entity offsets are UTF-16 code units, just like JS string lengths.
  const entities = [{ type: "text_link", offset: text.length - t.link.length, length: t.link.length, url }];
  return { text, entities };
}

export function buildDeployApprovalCardPayload(info, localeRaw = "en") {
  if (!info?.repo) return null;
  const runId = Number(info.runId);
  const envId = Number(info.envId);
  if (![runId, envId].every(n => Number.isSafeInteger(n) && n > 0)) return null;
  const headSha = String(info.headSha || "").trim().toLowerCase();
  if (!/^[0-9a-f]{40}$/.test(headSha)) return null;
  const locale = resolveLocale(localeRaw);
  const repo = String(info.repo);
  const card = {
    kind: "deploy", repo, runId, envId, headSha, locale,
    envName: String(info.envName || "protected"),
    url: `https://github.com/${repo}/actions/runs/${runId}`,
    summary: prLine(info.mergedPrs || [], locale, repo.split("/").pop()),
  };
  return { ...card, ...renderDeployCard(card) };
}

async function keyboard(card, secret, ops, exp) {
  const { repo, runId, envId, headSha } = card;
  const t = COPY[card.locale || "en"];
  const row = await Promise.all(ops.map(async op => ({
    text: t[op],
    callback_data: await signDeployCallback(secret, op, repo, runId, envId, headSha, exp),
  })));
  return { inline_keyboard: [row] };
}

export async function buildDeployInitialKeyboard(card, secret, nowSec = Math.floor(Date.now() / 1000)) {
  if (card?.kind !== "deploy" || !secret) return undefined;
  return keyboard(card, secret, ["a", "r"], nowSec + INITIAL_TTL_SEC);
}

export function buildDeployConfirmation(card, secret, op, nowSec) {
  return keyboard(card, secret, [op.toUpperCase(), "x"], nowSec + CONFIRM_TTL_SEC);
}

export function deployTarget(message) {
  const link = message.entities?.find(e => e.type === "text_link")?.url;
  // Cards sent before the upgrade contain a plain URL.
  const match = String(link || message.text).match(/https:\/\/github\.com\/([\w.-]+\/[\w.-]+)\/actions\/runs\/(\d+)/);
  const runId = Number(match?.[2]);
  if (!Number.isSafeInteger(runId) || runId < 1) return null;
  return { repo: match[1], runId };
}
