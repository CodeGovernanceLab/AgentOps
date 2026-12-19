// Signed endpoints and Telegram two-step confirmation for one-time trust-root
// `.github/` push permits. Never weakens PR merge `owner-approved` rules.

import { batchStoreClient } from "./batch_store.js";
import { callbackMac, verifySignature } from "./signature.js";
import { constantTimeEqual, resolveLocale, tgApi } from "./telegram_api.js";

const COPY = {
  zh: {
    header: "🔐 Trust-root .github/ 一次性推送许可",
    branch: "分支",
    commit: "提交",
    paths: "改动路径",
    pushWarn: "⚠️ 包含 push 触发器变更，请务必确认非 main 分支无静态凭据暴露",
    note: "说明：仅放行这一次工作分支 push（10 分钟有效、单次消费）；PR 合并仍需 owner-approved。",
    step1: "下一步：核对路径后点击批准（需二次确认）",
    step2: "下一步：5 分钟内确认签发一次性推送许可",
    approved: "✅ 一次性推送许可已签发（10 分钟内单次有效）",
    cancelled: "已取消推送许可请求",
    expired: "许可已过期",
    stale: "许可卡片已失效或已处理",
    btnApprove: "✅ 批准推送",
    btnConfirm: "✅ 确认签发",
    btnCancel: "取消",
  },
  en: {
    header: "🔐 One-time trust-root .github/ push permit",
    branch: "Branch",
    commit: "Commit",
    paths: "Changed paths",
    pushWarn: "⚠️ Modifies push-triggered workflow; ensure non-default branches hold no credentials",
    note: "Note: authorizes one work-branch push only (10 min TTL, single-use); PR merge still requires owner-approved.",
    step1: "Next step: review paths and tap Approve (two-step confirmation)",
    step2: "Next step: confirm within 5 min to issue the one-time push permit",
    approved: "✅ One-time push permit issued (single-use, 10 min TTL)",
    cancelled: "Push permit request cancelled",
    expired: "Permit expired",
    stale: "Permit card expired or already handled",
    btnApprove: "✅ Approve push",
    btnConfirm: "✅ Confirm permit",
    btnCancel: "Cancel",
  },
};

function allowedOwner(env, repo) {
  return /^[\w.-]+\/[\w.-]+$/.test(String(repo || ""))
    && String(env.ALLOWED_OWNERS || "").toLowerCase().split(/[\s,]+/).includes(String(repo).split("/")[0].toLowerCase());
}

export async function signPermitCallback(secret, op, id, ver) {
  const prefix = `t1:${op}:${id}:${ver.toString(36)}`;
  return prefix + ":" + await callbackMac(secret, prefix);
}

export async function verifyPermitCallback(secret, token) {
  const parts = /^t1:([aAx]):([a-f0-9]{20}):([a-z0-9]{1,6}):[a-f0-9]{16}$/.exec(String(token || ""));
  if (!parts) return null;
  const args = { op: parts[1], id: parts[2], ver: parseInt(parts[3], 36) };
  return constantTimeEqual(token, await signPermitCallback(secret, args.op, args.id, args.ver)) ? args : null;
}

function renderPermitText(record, locale) {
  const t = COPY[resolveLocale(locale)];
  const pathList = record.paths.slice(0, 8).map(p => `- ${p}`).join("\n");
  const extra = record.paths.length > 8 ? `\n(+${record.paths.length - 8} more)` : "";
  const lines = [
    `${t.header} · ${record.repo}`,
    `${t.branch}: ${record.branch} · ${t.commit}: ${record.head_sha.slice(0, 7)}`,
    `${t.paths}:\n${pathList}${extra}`,
  ];
  if (record.adds_push_trigger) lines.push(t.pushWarn);
  lines.push(t.note);
  if (record.stage === "confirm") lines.push(t.step2);
  else if (record.stage === "approved") lines.push(t.approved);
  else if (record.stage === "cancelled") lines.push(t.cancelled);
  else if (record.stage === "expired") lines.push(t.expired);
  else lines.push(t.step1);
  return lines.join("\n\n");
}

async function permitKeyboard(record, locale, secret) {
  const t = COPY[resolveLocale(locale)];
  if (record.stage === "pending") {
    return {
      inline_keyboard: [[
        { text: t.btnApprove, callback_data: await signPermitCallback(secret, "a", record.id, record.ver) },
        { text: t.btnCancel, callback_data: await signPermitCallback(secret, "x", record.id, record.ver) },
      ]],
    };
  }
  if (record.stage === "confirm") {
    return {
      inline_keyboard: [[
        { text: t.btnConfirm, callback_data: await signPermitCallback(secret, "A", record.id, record.ver) },
        { text: t.btnCancel, callback_data: await signPermitCallback(secret, "x", record.id, record.ver) },
      ]],
    };
  }
  return { inline_keyboard: [] };
}

async function verifySignedPermitRequest(request, env, domain) {
  const secret = String(env.PERMIT_SIGNING_SECRET || "").trim();
  if (!secret) return { error: new Response("permit endpoint disabled\n", { status: 503 }) };
  const raw = await request.text();
  const sig = request.headers.get("x-agentops-permit") || "";
  if (!(await verifySignature(secret, `${domain}\n${raw}`, sig))) {
    return { error: new Response("unauthorized\n", { status: 401 }) };
  }
  try {
    return { body: JSON.parse(raw) };
  } catch {
    return { error: new Response("bad json\n", { status: 400 }) };
  }
}

export async function handlePermitRequest(request, env, fetchImpl = fetch, nowSec = Math.floor(Date.now() / 1000)) {
  const verified = await verifySignedPermitRequest(request, env, "agentops-permit-request");
  if (verified.error) return verified.error;
  const { repo, branch, head_sha, paths, adds_push_trigger } = verified.body || {};
  const store = batchStoreClient(env);
  const webhookSecret = String(env.TELEGRAM_WEBHOOK_SECRET || "").trim();
  if (!store || !env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID || !env.TELEGRAM_OWNER_USER_ID || !webhookSecret) {
    return new Response("telegram permit delivery unavailable\n", { status: 503 });
  }
  if (!allowedOwner(env, repo)) return new Response("forbidden owner\n", { status: 403 });
  const res = await store.call("permit", {
    op: "request", repo, branch, head_sha, paths, adds_push_trigger: Boolean(adds_push_trigger),
    chat: String(env.TELEGRAM_CHAT_ID), now: nowSec,
  });
  if (!res?.ok) return Response.json({ ok: false, error: res?.error || "invalid_request" }, { status: 400 });
  const locale = resolveLocale(env.TELEGRAM_LOCALE);
  const sent = await tgApi(fetchImpl, env.TELEGRAM_BOT_TOKEN, "sendMessage", {
    chat_id: env.TELEGRAM_CHAT_ID,
    text: renderPermitText(res.record, locale),
    disable_web_page_preview: true,
    reply_markup: await permitKeyboard(res.record, locale, webhookSecret),
  });
  const messageId = sent?.result?.message_id;
  await store.call("permit", { op: "sent", id: res.record.id, ver: res.record.ver, messageId, now: nowSec });
  return Response.json({ ok: true, id: res.record.id, exp: res.record.exp }, { status: 202 });
}

export async function handlePermitConsume(request, env, nowSec = Math.floor(Date.now() / 1000)) {
  const verified = await verifySignedPermitRequest(request, env, "agentops-permit-consume");
  if (verified.error) return verified.error;
  const { id, repo, branch, head_sha } = verified.body || {};
  const store = batchStoreClient(env);
  if (!store) return new Response("store unavailable\n", { status: 503 });
  if (!allowedOwner(env, repo)) return Response.json({ ok: false, error: "forbidden_owner" }, { status: 403 });
  const res = await store.call("permit", { op: "consume", id, repo, branch, head_sha, now: nowSec });
  if (!res?.ok) return Response.json({ ok: false, error: res?.error || "denied" }, { status: 403 });
  return Response.json({ ok: true, id: res.record.id, used_at: res.record.used_at }, { status: 200 });
}

export async function handlePermitCallback(ctx) {
  const { cb, env, owners, nowSec, chatId, answer, edit, secret, locale } = ctx;
  const t = COPY[resolveLocale(locale)];
  const args = await verifyPermitCallback(secret, cb.data);
  const store = batchStoreClient(env);
  const res = args && await store?.call("permit", {
    ...args, now: nowSec, chat: chatId, messageId: cb.message.message_id,
  });
  if (!res?.ok) {
    if (res?.record) await edit(renderPermitText(res.record, locale), { inline_keyboard: [] }).catch(() => undefined);
    await answer(res?.error === "expired" ? t.expired : t.stale, true);
    return new Response("ok\n");
  }
  if (!owners.includes(res.record.repo.split("/")[0].toLowerCase())) {
    await answer(ctx.t.errUnauthorized, true);
    return new Response("forbidden\n", { status: 403 });
  }
  await edit(renderPermitText(res.record, locale), await permitKeyboard(res.record, locale, secret));
  if (res.record.stage === "confirm") await answer(ctx.t.toastStep2);
  else if (res.record.stage === "approved") await answer(t.approved);
  else if (res.record.stage === "cancelled") await answer(t.cancelled);
  else await answer(res.record.expired ? t.expired : t.stale);
  return new Response("ok\n");
}
