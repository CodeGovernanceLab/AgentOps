// Decision cards wait a few minutes for others (`CARD_COLLECT_MINUTES`), because agents open the
// pull requests of one matter one after the other. Then everything goes out as one card.
// The wait changes only when a card is sent: each pull request is read again before that, and the
// approval itself stays the same two-step, per-item check as before (see batch.js).
import { batchStoreClient } from "./batch_store.js";
import { maybeBatchCard } from "./batch.js";
import { remember } from "./notifications.js";
import { buildInitialKeyboard, resolveLocale, tgApi } from "./telegram.js";

// Reasons why nobody has to decide any more. The event that ends such a state brings a new card.
const SETTLED = new Set(["closed", "head_changed", "hold", "already_approved"]);

async function deliver(env, store, card, fetchImpl, nowSec) {
  const key = card.meta.repo + "#" + card.meta.pr;
  const result = await maybeBatchCard(env, card, {
    collected: true, locale: resolveLocale(env.TELEGRAM_LOCALE), fetchImpl, nowSec,
  });
  if (result.handled) {
    const keys = result.batch.items.map((it) => it.key);
    await store.call("pool_release", { keys, batch: result.batch.id });
    return keys;
  }
  if (!result.closed && !SETTLED.has(result.reason)) {
    const sent = await tgApi(fetchImpl, env.TELEGRAM_BOT_TOKEN, "sendMessage", {
      chat_id: env.TELEGRAM_CHAT_ID, text: card.text, disable_web_page_preview: true,
      disable_notification: Boolean(card.silent),
      reply_markup: await buildInitialKeyboard(card, env.TELEGRAM_WEBHOOK_SECRET, nowSec),
    });
    const id = sent.result.message_id;
    await remember(env, card, id).catch(() => console.warn("card tracking failed"));
    await result.afterSend?.(id).catch(() => undefined);
  }
  await store.call("pool_release", { keys: [key] });
  return [key];
}

export async function deliverCollected(env, fetchImpl = fetch, nowMs = Date.now()) {
  const store = batchStoreClient(env);
  const { due, cards } = await store.call("collect_due", { nowMs });
  if (!due) return;
  const done = new Set();
  for (const card of cards) {
    const { repo, pr } = card.meta;
    if (done.has(repo + "#" + pr)) continue;
    try {
      const keys = await deliver(env, store, card, fetchImpl, Math.floor(nowMs / 1000));
      keys.forEach((key) => done.add(key));
    } catch {
      console.warn("collected card not sent, will try again");
    }
  }
  await store.call("collect_end", { nowMs });
}
