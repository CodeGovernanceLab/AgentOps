import { batchStoreClient, MAX_BATCH_ITEMS } from "./batch_store.js";
import { batchItem, buildBatchKeyboard, dailyBatch, renderBatchText, validateReadyPr } from "./batch.js";
import { buildInitialKeyboard, decisionCard, resolveLocale, resolveOwnerPat, tgApi } from "./telegram.js";
import { verifySignature } from "./signature.js";
import { prChange, withStatus } from "./pr_state.js";
import { inspectOwnerPr, ownerApi } from "./owner_evidence.js";
import { publishOwnerCard, reserveDecision, sendReserved } from "./owner_cards.js";
import { toggleReceipt, toggleSummary } from "./toggles.js";

function allowed(env, repo) {
  return /^[\w.-]+\/[\w.-]+$/.test(repo) &&
    String(env.ALLOWED_OWNERS || "").toLowerCase().split(/[\s,]+/).includes(repo.split("/")[0].toLowerCase());
}

export async function remember(env, card, id) {
  const store = batchStoreClient(env);
  if (!store || !id || !card?.isPr) return;
  const key = card.repo + "#" + card.pr;
  await store.call("remember", { key, card: {
    key, head: card.meta?.head_sha, text: card.text, chat_id: env.TELEGRAM_CHAT_ID, message_id: id,
  } });
}

export async function updateNotifications(event, payload, env, fetchImpl = fetch) {
  if (!allowed(env, payload.repository?.full_name) || !env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) return;
  const store = batchStoreClient(env);
  const locale = resolveLocale(env.TELEGRAM_LOCALE);
  if (event === "issue_comment") {
    const receipt = toggleReceipt(payload, env);
    if (!receipt) return;
    if (store) {
      try { return await store.call("ops", { receipt }); }
      catch { console.warn("toggle queue unavailable"); }
    }
    return tgApi(fetchImpl, env.TELEGRAM_BOT_TOKEN, "sendMessage", {
      chat_id: env.TELEGRAM_CHAT_ID, text: toggleSummary([receipt], locale === "zh"),
    });
  }
  const change = event === "pull_request" && prChange(payload, locale);
  if (!store || !change) return;
  return updatePrCards(env, store, change, locale, fetchImpl);
}

async function updatePrCards(env, store, change, locale, fetchImpl) {
  const nowSec = Math.floor(Date.now() / 1000);
  const { cards, batches } = await store.call("pr_change", { ...change, nowSec });
  const edit = async (msg, text, reply_markup = { inline_keyboard: [] }) => {
    if (String(msg.chat_id) !== String(env.TELEGRAM_CHAT_ID)) return;
    await tgApi(fetchImpl, env.TELEGRAM_BOT_TOKEN, "editMessageText", {
      chat_id: msg.chat_id, message_id: msg.message_id, text, reply_markup, disable_web_page_preview: true,
    }).catch(() => console.warn("PR card edit failed"));
  };
  for (const card of cards) {
    const head = change.action === "labeled" && change.label === "owner-approved" ? change.head || card.head : undefined;
    await edit(card, withStatus(card.text, change.status, head));
  }
  for (const b of batches) {
    const kb = !b.used && !b.expired && env.TELEGRAM_WEBHOOK_SECRET
      ? await buildBatchKeyboard(b, env.TELEGRAM_WEBHOOK_SECRET, locale, nowSec) : undefined;
    await edit(b, renderBatchText(b, locale), kb);
  }
}

async function inspectDaily(env, item, locale, fetchImpl) {
  const { repo, number: pr, head_sha, tier, title, reason, required, stale } = item;
  if (!allowed(env, repo) || !Number.isSafeInteger(pr) || pr < 1 || !/^[0-9a-f]{40}$/.test(head_sha)
    || !["RED", "YELLOW"].includes(tier) || !Array.isArray(required)) return null;
  const pat = resolveOwnerPat(env, repo);
  if (!pat) return null;
  const live = await validateReadyPr(fetchImpl, pat, { repo, pr, head: head_sha, required, stale, daily: true }, locale);
  if (live.reason === "api_error") return null;
  if (!live.ok && live.reason !== "deploy") return { skip: true };
  if (stale) return dailyRenewal(env, item, fetchImpl);
  const deploy = item.deploy || live.reason === "deploy";
  const card = decisionCard({
    meta: { repo, pr, head_sha, deploy }, tier, repo, pr, title, reason, locale,
    url: "https://github.com/" + repo + "/pull/" + pr, canApprove: true, isPr: true, interactive: true,
  });
  const delivery = await reserveDecision(env, card.meta);
  if (!delivery) return { skip: true };
  return { card: { ...card, required, daily: true }, single: deploy, delivery };
}

async function dailyRenewal(env, item, fetchImpl) {
  const { repo, number: pr, head_sha: head } = item;
  const api = ownerApi(env, repo, fetchImpl);
  const live = await inspectOwnerPr(env, api, { repo, pr, head });
  if (live?.kind !== "renew") return null;
  await publishOwnerCard(env, live, fetchImpl);
  return { skip: true };
}

// Same bot and chat as the scheduled digest. This endpoint only sends cards.
// Approvals still require a signed, two-step callback from the configured Owner.
export async function daily(request, env, fetchImpl = fetch) {
  const raw = await request.text();
  if (!await verifySignature(env.TELEGRAM_BOT_TOKEN, "agentops-daily\n" + raw, request.headers.get("x-agentops-digest"))) {
    return new Response(null, { status: 401 });
  }
  const { items, ts, chat } = JSON.parse(raw);
  const now = Math.floor(Date.now() / 1000);
  if (!Number.isSafeInteger(ts) || Math.abs(ts - now) > 300 || !chat || chat !== env.TELEGRAM_CHAT_ID
    || !Array.isArray(items) || items.length > MAX_BATCH_ITEMS) return new Response(null, { status: 400 });
  const store = batchStoreClient(env);
  const handled = [];
  if (!store || !env.TELEGRAM_OWNER_USER_ID || !env.TELEGRAM_WEBHOOK_SECRET) return Response.json({ handled });
  return sendDaily(env, store, items, now, fetchImpl);
}

async function sendDaily(env, store, items, now, fetchImpl) {
  const chat = env.TELEGRAM_CHAT_ID;
  const handled = [];
  const locale = resolveLocale(env.TELEGRAM_LOCALE);
  const { skipped } = await store.call("daily_skips", { items });
  const batch = [], singles = [];
  for (const [index, item] of items.entries()) {
    if (skipped.includes(index)) { handled.push(index); continue; }
    const entry = await inspectDaily(env, item, locale, fetchImpl).catch(() => null);
    if (!entry) continue;
    if (entry.skip) handled.push(index);
    else (entry.single ? singles : batch).push({ index, ...entry });
  }
  if (batch.length >= 2) {
    try {
      await sendReserved(batch.map(e => e.delivery), () =>
        dailyBatch(env, store, batch.map(e => batchItem(e.card, now)), locale, now, fetchImpl));
      handled.push(...batch.map(e => e.index));
    } catch { console.warn("Daily batch delivery incomplete"); }
  } else singles.push(...batch);
  for (const { index, card, delivery } of singles) {
    try {
      const id = await sendReserved([delivery], async () => tgApi(fetchImpl, env.TELEGRAM_BOT_TOKEN, "sendMessage", {
        chat_id: chat, text: card.text, disable_web_page_preview: true,
        reply_markup: card.canApprove ? await buildInitialKeyboard(card, env.TELEGRAM_WEBHOOK_SECRET, now) : undefined,
      }));
      handled.push(index);
      await remember(env, card, id);
    } catch { console.warn("Daily card delivery incomplete"); }
  }
  return Response.json({ handled });
}
