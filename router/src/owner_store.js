import { prHeading } from "./pr_state.js";

// All transitions run on BatchStoreCore's serialized queue. One slot per PR and
// action, shared by immediate, daily and state-driven decisions.
function slot(item) {
  if (item.kind === "update") return "update";
  if (item.kind === "digest_queued") return "digest_queued";
  if (["decision", "renew"].includes(item.kind)) return "decision";
  return "merge";
}

const keyOf = item => "owner:" + slot(item) + ":" + item.repo + "#" + item.pr;
const pointer = id => "button:" + id;
const ttl = 72 * 3600;
const sendTimeout = 10 * 60;

export function sameSnapshot(card, live) {
  if (!live) return false;
  // A renewal approves the head. It stays valid when only the base branch moved on.
  return ["kind", "head", "base", "tip", "ref", "event", "fingerprint", "deploy", "labels"]
    .every(field => card[field] === live[field] || (field === "base" && card.kind === "renew"));
}

function duplicate(old, item, chat, now) {
  if (!old || old.chat !== chat || old.kind !== item.kind) return false;
  if (old.head !== item.head || old.fingerprint !== item.fingerprint) return false;
  if (item.deploy && !old.deploy && item.kind === "decision") return false;
  // A missing Telegram receipt must not consume the entire button lifetime.
  if (old.stage === "sending") return now < old.exp - ttl + sendTimeout;
  // A label event can invalidate a delivered action without changing CI.
  // Do not suppress its replacement with a button the callback would reject.
  if (old.exp < now) return false;
  if (["decision", "digest_queued"].includes(item.kind) || old.stage === "used") return true;
  return Boolean(old.messageId) && sameSnapshot(old, item);
}

async function reserve(storage, { item, now, chat }) {
  const key = keyOf(item);
  const old = await storage.get(key);
  if (duplicate(old, item, chat, now)) return { ok: false };
  const id = crypto.randomUUID().replaceAll("-", "").slice(0, 20);
  const record = { ...item, chat, id, exp: now + ttl, ver: 1, stage: "sending" };
  await storage.put(key, record);
  await storage.put(pointer(id), key);
  if (old) await storage.delete(pointer(old.id));
  return { ok: true, record, replaced: pendingMessage(old) };
}

async function release(storage, key, card, reviewed) {
  if (!["sending", "used"].includes(card.stage)) return { ok: false };
  // An accepted review can change blocked to clean. Keep only a wakeup hint
  // for that head. The next card still requires all checks and confirmation.
  if (reviewed && card.kind === "review") {
    await storage.put("review:" + card.repo + "#" + card.pr, card.head);
  }
  await storage.delete(key);
  await storage.delete(pointer(card.id));
  return { ok: true };
}

export async function ownerTransition(storage, args) {
  const { op, id, ver, now } = args;
  if (op === "reserve") return reserve(storage, args);
  if (op === "changed") return {
    changed: await storage.get("sync:" + args.key) === args.head,
    retryReview: await storage.get("review:" + args.key) === args.head,
  };
  const key = await storage.get(pointer(id));
  const card = key && await storage.get(key);
  if (!card || card.id !== id || card.ver !== ver) return { ok: false };
  if (op === "release") return release(storage, key, card, args.reviewed);
  if (op === "sent" && card.stage === "sending") {
    await storage.put(key, { ...card, messageId: args.messageId, stage: "waiting" });
    return { ok: true };
  }
  if (card.chat !== args.chat || !card.messageId || args.messageId !== card.messageId) return { ok: false };
  const next = transition(card, op, now);
  if (!next) return { ok: false };
  await storage.put(key, next);
  return { ok: true, record: next };
}

function transition(card, op, now) {
  if (now > card.exp) return null;
  const next = { ...card, ver: card.ver + 1 };
  if (card.stage === "waiting") {
    if (card.kind === "update") return op === "u" ? { ...next, stage: "used" } : null;
    if (op !== "a") return null;
    return { ...next, stage: "confirm", until: Math.min(card.exp, now + 300) };
  }
  if (card.stage !== "confirm") return null;
  if (op === "x" || now > card.until) return { ...next, stage: "waiting", expired: now > card.until };
  return op === "A" ? { ...next, stage: "used" } : null;
}

function pendingMessage(card) {
  if (!card?.messageId || card.stage === "used" || card.kind === "digest_queued") return;
  return { chat_id: card.chat, message_id: card.messageId, text: card.heading || prHeading(card), head: card.head };
}

function invalidated(card, change) {
  if (!card) return false;
  if (card.stage === "used") return change.action === "closed";
  if (change.action === "synchronize") return card.head !== change.head;
  if (change.head !== card.head && change.action !== "closed") return false;
  if (change.action === "labeled" && change.label === "owner-approved") {
    return change.batchApproved || card.kind === "decision";
  }
  return true;
}

export async function invalidateOwnerCards(storage, change, cards) {
  if (["synchronize", "closed"].includes(change.action)) await storage.delete("review:" + change.key);
  if (change.action === "synchronize") await storage.put("sync:" + change.key, change.head);
  if (change.action === "closed") {
    await storage.delete("sync:" + change.key);
    const qKey = "owner:digest_queued:" + change.key;
    const queued = await storage.get(qKey);
    if (queued) {
      await storage.delete(qKey);
      await storage.delete(pointer(queued.id));
    }
  }
  for (const action of ["decision", "merge", "update"]) {
    const key = "owner:" + action + ":" + change.key;
    const card = await storage.get(key);
    if (!invalidated(card, change)) continue;
    await storage.delete(key);
    await storage.delete(pointer(card.id));
    const message = pendingMessage(card);
    if (message) cards.push(message);
  }
}
