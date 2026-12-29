import { briefLead } from "./brief.js";
import { batchStoreClient, MAX_BATCH_ITEMS } from "./batch_store.js";
import { batchItem, dailyBatch, maybeBatchCard, updatePrCards, validateReadyPr } from "./batch.js";
import { buildDecisionCardPayload, buildInitialKeyboard, decisionCard, resolveLocale, resolveOwnerPat, tgApi } from "./telegram.js";
import { verifySignature } from "./signature.js";
import { prChange } from "./pr_state.js";
import { inspectOwnerPr, ownerApi } from "./owner_evidence.js";
import { publishOwnerCard, reserveDecision, reserveDelivery, sendReserved } from "./owner_cards.js";
import { toggleReceipt, toggleSummary } from "./toggles.js";

const DEFAULT_COORDINATOR_LOGIN = "cgl-agent-coordinator[bot]";

// A decision that is not urgent: the full card with its buttons, sent without a sound.
export function buildSilentCard(payload, coordinatorLogin = DEFAULT_COORDINATOR_LOGIN, localeRaw = "en", interactive = false) {
  const issue = payload?.issue;
  if (!issue?.pull_request || issue.state === "closed" || issue.labels?.some(l => l.name === "owner-approved")) return null;
  const card = buildDecisionCardPayload(payload, coordinatorLogin, localeRaw, interactive, true);
  return card?.meta ? card : null;
}

// Done when a batch card shows this pull request, or it closed meanwhile. Any failure falls
// back to the single card.
async function joinBatch(env, card, interactive, locale, fetchImpl) {
  if (!interactive) return {};
  try {
    const { handled, held, batch, afterSend, closed } = await maybeBatchCard(env, { ...card, silent: true }, { locale, fetchImpl });
    const { repo, pr, head_sha: head } = card.meta;
    const shown = held || handled && batch.items.some(it => it.repo === repo && it.pr === pr && it.head === head);
    return { afterSend, done: closed || shown };
  } catch {
    console.warn("silent batch failed");
    return {};
  }
}

// The daily digest repeats what is still open, so this uses its own delivery record.
export async function deliverSilentCard(payload, env, locale, fetchImpl = fetch) {
  if (!allowed(env, payload?.repository?.full_name) || !env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) return false;
  const interactive = Boolean(env.TELEGRAM_WEBHOOK_SECRET && env.TELEGRAM_OWNER_USER_ID);
  const card = buildSilentCard(payload, env.COORDINATOR_LOGIN || undefined, locale, interactive);
  if (!card) return false;
  const item = { kind: "digest_queued", repo: card.repo, pr: card.pr, head: card.meta.head_sha };
  const hasStore = Boolean(env.APPROVAL_BATCH_STORE);
  const delivery = hasStore ? await reserveDelivery(env, item, fetchImpl) : null;
  if (hasStore && !delivery) return false;
  let batch = {};
  const send = async () => {
    batch = await joinBatch(env, card, interactive, locale, fetchImpl);
    return batch.done ? undefined : tgApi(fetchImpl, env.TELEGRAM_BOT_TOKEN, "sendMessage", {
      chat_id: env.TELEGRAM_CHAT_ID,
      text: card.text,
      disable_web_page_preview: true,
      disable_notification: true,
      reply_markup: interactive ? await buildInitialKeyboard(card, env.TELEGRAM_WEBHOOK_SECRET) : undefined,
    });
  };
  try {
    const id = delivery ? await sendReserved([delivery], send) : (await send(), undefined);
    await remember(env, card, id);
    if (id) await batch.afterSend?.(id).catch(() => undefined);
    return true;
  } catch {
    console.warn("silent card delivery failed");
    return false;
  }
}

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
  const locale = resolveLocale(env.TELEGRAM_LOCALE);
  if (event === "issue_comment") {
    const receipt = toggleReceipt(payload, env);
    if (!receipt) return;
    const store = batchStoreClient(env);
    if (store) {
      try { return await store.call("ops", { receipt }); }
      catch { console.warn("toggle queue unavailable"); }
    }
    return tgApi(fetchImpl, env.TELEGRAM_BOT_TOKEN, "sendMessage", {
      chat_id: env.TELEGRAM_CHAT_ID, text: toggleSummary([receipt], locale === "zh"),
    });
  }
  const change = event === "pull_request" && prChange(payload, locale);
  if (change) return updatePrCards(env, change, locale, fetchImpl);
}

async function inspectDaily(env, item, locale, fetchImpl) {
  const { repo, number: pr, head_sha, tier, title, brief, reason, required, stale } = item;
  if (!allowed(env, repo) || !Number.isSafeInteger(pr) || pr < 1 || !/^[0-9a-f]{40}$/.test(head_sha)
    || !["RED", "YELLOW"].includes(tier) || !Array.isArray(required)) return null;
  const pat = resolveOwnerPat(env, repo);
  if (!pat) return null;
  const live = await validateReadyPr(fetchImpl, pat, { repo, pr, head: head_sha, required, stale, daily: true }, locale, env);
  if (live.reason === "api_error") return null;
  if (!live.ok && live.reason !== "deploy") return { skip: true };
  if (stale) return dailyRenewal(env, item, locale, fetchImpl);
  const deploy = item.deploy || live.reason === "deploy";
  const card = decisionCard({
    meta: { repo, pr, head_sha, deploy }, tier, repo, pr, title, brief, reason, locale,
    url: "https://github.com/" + repo + "/pull/" + pr, canApprove: true, isPr: true, interactive: true,
  });
  const delivery = await reserveDecision(env, card.meta, card.heading, fetchImpl);
  if (!delivery) return { skip: true };
  return { card: { ...card, required, daily: true }, delivery };
}

async function dailyRenewal(env, item, locale, fetchImpl) {
  const { repo, number: pr, head_sha: head } = item;
  const api = ownerApi(env, repo, fetchImpl);
  const live = await inspectOwnerPr(env, api, { repo, pr, head });
  if (live?.kind !== "renew") return null;
  await publishOwnerCard(env, { ...live, title: briefLead(item.brief, locale) || live.title }, fetchImpl);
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
    else batch.push({ index, ...entry });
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
