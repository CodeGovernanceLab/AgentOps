// All reads, GitHub reviews and Telegram writes for a run share the Durable Object's
// promise queue. In particular, no second delivery can race sendMessage and storage.put.
import { telegramRequest } from "./telegram_api.js";
import {
  buildDeployApprovalCardPayload, buildDeployConfirmation, buildDeployInitialKeyboard,
  CONFIRM_TTL_SEC, INITIAL_TTL_SEC, renderDeployCard,
} from "./deploy_card.js";
import { FAILED, failedJob, pendingCards, pendingEnvIds } from "./deploy_lookup.js";
import { checkAndReview, stale } from "./deploy_review.js";

// After this time a send without an answer counts as lost: a second card is better than none.
const LOST_SEND_SEC = 600;
// A card that waited this long is buried: an event then moves it to the end of the chat, once.
const REMIND_AFTER_SEC = 6 * 3600;
const key = card => "env:" + card.envId;
const confirmation = state => state === "confirmApprove" || state === "confirmReject";
const chat = env => String(env.TELEGRAM_CHAT_ID).trim();

async function markup(env, card) {
  const secret = env.TELEGRAM_WEBHOOK_SECRET?.trim();
  if (secret && env.TELEGRAM_OWNER_USER_ID) {
    if (card.state === "waiting") return buildDeployInitialKeyboard(card, secret, card.issued);
    if (confirmation(card.state)) {
      const op = card.state === "confirmApprove" ? "a" : "r";
      return buildDeployConfirmation(card, secret, op, card.issued);
    }
  }
  return { inline_keyboard: [] };
}

async function publish(storage, env, card, fetchImpl) {
  const editing = Boolean(card.messageId);
  const method = editing ? "editMessageText" : "sendMessage";
  const body = {
    chat_id: card.chatId, message_id: card.messageId, disable_web_page_preview: true,
    ...renderDeployCard(card, card.state, card.failedJob), reply_markup: await markup(env, card),
  };
  // A lost send response is ambiguous. Reserve first so a retry cannot send a second card.
  await storage?.put(key(card), { ...card, dirty: true });
  const res = await telegramRequest(fetchImpl, env.TELEGRAM_BOT_TOKEN.trim(), method, body);
  const data = await res.json();
  const unchanged = editing && res.status === 400 && /message is not modified/i.test(data.description);
  if (!unchanged && (!res.ok || data.ok === false)) {
    if (!editing && data.ok === false) await storage.delete(key(card));
    throw new Error(`Telegram ${method}: ${res.status}`);
  }
  const messageId = card.messageId || data.result?.message_id;
  if (!messageId) throw new Error("Missing Telegram message ID");
  await storage?.put(key(card), { ...card, messageId, dirty: false });
}

function waitingIssueTime(old, now) {
  if (old?.state === "waiting" && now <= old.issued + INITIAL_TTL_SEC) return old.issued;
  return now;
}

async function moveToEnd(storage, env, old, card, now, fetchImpl) {
  await publish(storage, env, {
    ...card, state: "waiting", issued: now, sentAt: now, reminded: true, chatId: chat(env), failedJob: old.failedJob,
  }, fetchImpl);
  // The new card is there already, and the buttons of the old one no longer match.
  await telegramRequest(fetchImpl, env.TELEGRAM_BOT_TOKEN.trim(), "deleteMessage",
    { chat_id: old.chatId, message_id: old.messageId }).catch(() => undefined);
  return true;
}

async function upsert(storage, env, card, fetchImpl) {
  const now = Math.floor(Date.now() / 1000);
  const stored = await storage.get(key(card));
  const lost = stored && !stored.messageId && now >= stored.issued + LOST_SEND_SEC;
  const old = lost ? undefined : stored;
  const sameAttempt = old?.attempt === card.attempt;
  if (old) {
    if (old.chatId !== chat(env) || old.attempt > card.attempt) return false;
    if (!old.messageId) throw new Error("Deployment send outcome unknown");
    const expired = confirmation(old.state) && now > old.issued + CONFIRM_TTL_SEC;
    if (sameAttempt && old.state !== "waiting" && !expired) {
      if (old.dirty) await publish(storage, env, old, fetchImpl);
      return false;
    }
  }
  const previous = sameAttempt ? old : undefined;
  const sentAt = previous?.sentAt || previous?.issued || now;
  if (previous?.state === "waiting" && !previous.reminded && now >= sentAt + REMIND_AFTER_SEC) {
    return moveToEnd(storage, env, previous, card, now, fetchImpl);
  }
  await publish(storage, env, {
    ...card, state: "waiting", issued: waitingIssueTime(previous, now), chatId: chat(env),
    messageId: old?.messageId, failedJob: previous?.failedJob, sentAt, reminded: previous?.reminded,
  }, fetchImpl);
  return true;
}

function matchesButton(card, args) {
  if (card.messageId !== args.messageId || !card.headSha.startsWith(args.headRef)) return false;
  if (card.state === "waiting") {
    return args.expSec === card.issued + INITIAL_TTL_SEC && ["a", "r"].includes(args.op);
  }
  if (!confirmation(card.state) || args.expSec !== card.issued + CONFIRM_TTL_SEC) return false;
  return args.op === "x" || args.op === (card.state === "confirmApprove" ? "A" : "R");
}

const NEXT = { a: "confirmApprove", r: "confirmReject", x: "waiting", A: "approved", R: "rejected" };

function toast(op, locale) {
  const zh = locale === "zh";
  if (op === "x") return zh ? "已取消" : "Cancelled";
  if (confirmation(NEXT[op])) return zh ? "请在 5 分钟内确认" : "Confirm within 5 minutes";
  return zh ? "已完成" : "Done";
}

export async function reviewDeployment(storage, env, args, fetchImpl) {
  if (!args.messageId) return stale(args.locale);
  const current = await storage?.get(key(args));
  if (current && (current.chatId !== chat(env) || !matchesButton(current, args))) return stale(args.locale);
  if (storage && !current && !args.legacy) return stale(args.locale);
  const live = await checkAndReview(env, args, current, fetchImpl);
  if (live.error) {
    if (live.resolvedState && current && (current.state === "waiting" || confirmation(current.state))) {
      await publish(storage, env, { ...current, state: live.resolvedState }, fetchImpl);
    }
    return live.error;
  }
  // Adopt a signed pre-upgrade card only after validating it against GitHub.
  const card = current || {
    ...buildDeployApprovalCardPayload({ ...args, headSha: live.head, envName: live.envName }, args.locale),
    chatId: chat(env), messageId: args.messageId, attempt: live.attempt,
  };
  await publish(storage, env, { ...card, state: NEXT[args.op], issued: args.nowSec }, fetchImpl);
  return { text: toast(args.op, args.locale), published: true };
}

function finalState(conclusion) {
  if (conclusion === "success") return "success";
  if (FAILED.has(conclusion)) return "failure";
  return "cancelled";
}

async function complete(storage, env, args, fetchImpl) {
  const cards = await storage.list({ prefix: "env:" });
  let edited = false;
  for (const card of cards.values()) {
    if (card.chatId !== chat(env) || !card.messageId || card.state === "rejected") continue;
    if (args.attempt && args.attempt !== card.attempt) continue;
    if (await updateResult(storage, env, card, args, fetchImpl)) edited = true;
  }
  return edited;
}

async function updateResult(storage, env, card, args, fetchImpl) {
  // Only the run decides success/failure. A single job can finish before deployment starts.
  if (args.type === "failed_job") {
    if (card.failedJob || ["success", "cancelled"].includes(card.state)) return false;
    const next = { ...card, failedJob: args.jobName };
    if (card.state !== "failure") {
      await storage.put(key(card), next);
      return false;
    }
    await publish(storage, env, next, fetchImpl);
    return true;
  }
  const state = finalState(args.conclusion);
  if (card.state === state && !card.dirty) return false;
  const next = { ...card, state };
  if (state === "failure" && !next.failedJob) {
    next.failedJob = await failedJob(env, card, fetchImpl).catch(() => "");
  }
  await publish(storage, env, next, fetchImpl);
  return true;
}

async function reconcileInProgress(storage, env, args, fetchImpl) {
  const cards = await storage.list({ prefix: "env:" });
  const active = [...cards.values()].filter(card =>
    card.chatId === chat(env) && card.messageId
    && (card.state === "waiting" || confirmation(card.state))
    && (!args.attempt || args.attempt === card.attempt),
  );
  if (!active.length) return false;
  const stillPending = await pendingEnvIds(env, args, fetchImpl).catch(() => null);
  if (!stillPending) return false;
  let edited = false;
  for (const card of active) {
    if (stillPending.has(card.envId)) continue;
    await publish(storage, env, { ...card, state: "resolved" }, fetchImpl);
    edited = true;
  }
  return edited;
}

export async function handleDeployment(storage, env, args, fetchImpl = fetch) {
  if (args.type === "review") return reviewDeployment(storage, env, args, fetchImpl);
  if (args.type === "in_progress") return reconcileInProgress(storage, env, args, fetchImpl);
  if (args.type !== "waiting") return complete(storage, env, args, fetchImpl);
  const cards = await pendingCards(env, args, fetchImpl);
  let sent = false;
  for (const card of cards) {
    if (await upsert(storage, env, card, fetchImpl)) sent = true;
  }
  return sent;
}
