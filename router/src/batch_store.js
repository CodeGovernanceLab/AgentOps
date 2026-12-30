// Server-side storage for Telegram batch-approval cards.
//
// Telegram callback_data is limited to 64 bytes, so the batch (repo, pr, full head sha, org) is kept
// here and the button only carries a signed batch id. `BatchStoreCore` is the whole logic; it works
// on any storage with get/put/delete/list (Durable Object storage in production, a Map in tests).
// All operations run through one promise chain, so `claim` is atomic even without input gates:
// a batch can be claimed exactly once and a concurrent double confirm cannot approve twice.

import { queueAdvisory, wakeAdvisory } from "./advisory.js";
import { approveBatchItem } from "./batch.js";
import { deliverCollected } from "./collect.js";
import { armBy, flushToggles, queueToggle, toggleSummary } from "./toggles.js";
import { prHeading } from "./pr_state.js";
import { tgApi } from "./telegram_api.js";
import { ownerTransition, invalidateOwnerCards } from "./owner_store.js";
import { permitTransition } from "./permit_store.js";
import { handleDeployment } from "./deploy_store.js";
import { stepSignal } from "./signal_step.js";

export const MAX_BATCH_ITEMS = 8;
const POOL_PREFIX = "pool:";
const BATCH_PREFIX = "batch:";
const ACTIVE_KEY = "active_batch";
const COLLECT_KEY = "collect";
const USED_RETENTION_SEC = 24 * 3600;

export class BatchStoreCore {
  constructor(storage) {
    this.storage = storage;
    this.chain = Promise.resolve();
  }

  run(fn) {
    const next = this.chain.then(fn, fn);
    this.chain = next.then(() => undefined, () => undefined);
    return next;
  }

  async call(op, args = {}) {
    const a = args || {};
    switch (op) {
      case "signal": return this.run(async () => {
        const key = "signal:" + a.key;
        const { state, result } = stepSignal(await this.storage.get(key), a.failed, a.nowMs, a.threshold);
        await this.storage.put(key, state);
        return result;
      });
      case "ops": return this.run(() => queueToggle(this.storage, a.receipt, Date.now()));
      case "daily_skips": return this.run(async () => {
        const skipped = [];
        for (const [i, it] of a.items.entries()) {
          const pool = await this.storage.get(POOL_PREFIX + it.repo + "#" + it.number);
          if (pool?.skip && pool.head === it.head_sha) skipped.push(i);
        }
        return { skipped };
      });
      case "remember": return this.run(() => this.remember(a));
      case "pr_change": return this.run(() => this.prChange(a));
      case "pool_add": return this.run(() => this.poolAdd(a.item, a.nowSec));
      case "pool_set_msg": return this.run(() => this.poolSetMsg(a.key, a.head, a.messageId, a.chatId));
      case "pool_remove": return this.run(() => this.poolRemove(a.keys, a.heads));
      case "pool_hold": return this.run(() => this.poolHold(a));
      case "pool_release": return this.run(() => this.poolRelease(a.keys, a.batch));
      case "collect_due": return this.run(() => this.collectDue(a.nowMs));
      case "collect_end": return this.run(() => this.collectEnd(a.nowMs));
      case "pool_mark_skipped": return this.run(() => this.poolMarkSkipped(a.key, a.head, a.item));
      default: return this.callBatch(op, a);
    }
  }

  callBatch(op, a) {
    switch (op) {
      case "run_seen": return this.run(() => this.runSeen(a));
      case "owner": return this.run(() => ownerTransition(this.storage, a));
      case "batch_active": return this.run(() => this.batchActive(a.nowSec));
      case "batch_create": return this.run(() => this.batchCreate(a.batch, a.nowSec));
      case "batch_upsert": return this.run(() => this.batchUpsert(a.id, a.items, a.nowSec));
      case "batch_get": return this.run(() => this.batchGet(a.id, a.nowSec));
      case "batch_set_msg": return this.run(() => this.batchSetMsg(a.id, a.chatId, a.messageId, a.quiet));
      case "batch_skip": return this.run(() => this.batchSkip(a.id, a.index, a.ver, a.nowSec));
      case "batch_claim": return this.run(() => this.batchClaim(a.id, a.ver, a.nowSec));
      case "batch_claimed_item": return this.run(() => this.batchClaimedItem(a.id, a.key));
      default: return { ok: false, error: "bad_op" };
    }
  }

  // Only an item of a batch that the Owner confirmed, and that was not skipped before.
  async batchClaimedItem(id, key) {
    const b = await this.storage.get(BATCH_PREFIX + id);
    return (b?.used && b.items.find((it) => it.key === key && !it.skipped)) || null;
  }

  // Run records get deleted, so keep the newest start. An unknown job counts from its first check.
  async runSeen({ key, startedMs, nowMs }) {
    const at = Math.max(await this.storage.get("run-seen:" + key) ?? nowMs, startedMs ?? 0);
    await this.storage.put("run-seen:" + key, at);
    return { at };
  }

  async remember({ key, card }) {
    const cards = await this.storage.get("card:" + key) || [];
    await this.storage.put("card:" + key, [...cards.slice(-7), card]);
    return { ok: true };
  }

  async prChange(change) {
    const { key, head, status, action, nowSec } = change;
    // The callback and its webhook describe the same transition, even when the
    // callback has more specific wording. Keep tracking later changes (e.g. merge).
    const lastChange = [action, change.label, head].join(":");
    const affected = it => it.key === key && it.lastChange !== lastChange && (action === "synchronize" ? it.head !== head :
      !head || !it.head || it.head === head || ["closed", "reopened"].includes(action));
    const remembered = await this.storage.get("card:" + key) || [];
    const cards = remembered.filter(affected);
    if (cards.length) {
      await this.storage.put("card:" + key, remembered.map(c => affected(c) ? { ...c, lastChange } : c));
    }
    const pool = await this.storage.get(POOL_PREFIX + key);
    if (pool && affected(pool)) {
      if (pool.skip) await this.storage.put(POOL_PREFIX + key, { ...pool, lastChange });
      else await this.storage.delete(POOL_PREFIX + key);
      if (pool.single_msg) {
        cards.push({ chat_id: pool.single_chat, message_id: pool.single_msg, text: pool.heading || prHeading(pool), head: pool.head });
      }
    }
    await invalidateOwnerCards(this.storage, change, cards);
    const batches = [];
    for (const [k, b] of await this.storage.list({ prefix: BATCH_PREFIX })) {
      if (b.used || !b.items.some(affected)) continue;
      const items = b.items.map(i => affected(i) ? { ...i, skipped: true, status, lastChange } : i);
      const next = { ...b, items, ver: b.ver + 1 };
      await this.storage.put(k, next);
      if (b.message_id) batches.push({ ...next, expired: nowSec > next.exp });
    }
    return { ok: true, cards, batches };
  }

  // ---- pool of READY items waiting for a second one ----
  async poolAdd(item, nowSec) {
    if (!item || !item.key) return { ok: false, error: "bad_item" };
    const prev = await this.storage.get(POOL_PREFIX + item.key);
    if (prev && prev.skip && prev.head === item.head) return { ok: true, skipped: true, items: [] };
    const sameHead = prev && prev.head === item.head;
    await this.storage.put(POOL_PREFIX + item.key, {
      ...item,
      ts: sameHead ? prev.ts : item.ts,
      skip: false,
      single_msg: sameHead ? prev.single_msg : undefined,
      single_chat: sameHead ? prev.single_chat : undefined,
      card: sameHead ? prev.card : undefined,
      batch: sameHead ? prev.batch : undefined,
    });
    return { ok: true, skipped: false, items: await this.poolList(nowSec) };
  }

  async poolList(nowSec) {
    const out = [];
    const map = await this.storage.list({ prefix: POOL_PREFIX });
    for (const [k, v] of map) {
      if (!v || (Number.isFinite(v.exp) && nowSec > v.exp)) {
        await this.storage.delete(k);
        continue;
      }
      if (!v.skip) out.push(v);
    }
    out.sort((a, b) => (a.ts || 0) - (b.ts || 0) || String(a.key).localeCompare(String(b.key)));
    return out;
  }

  // ---- cards that wait a few minutes for others, so that one matter gives one card ----
  // The first card starts the wait and later ones do not extend it.
  async poolHold({ key, head, card, nowMs, waitMs }) {
    const cur = await this.storage.get(POOL_PREFIX + key);
    if (!cur || cur.head !== head) return { ok: false };
    await this.storage.put(POOL_PREFIX + key, { ...cur, card });
    let wait = await this.storage.get(COLLECT_KEY);
    if (!wait) {
      wait = { until: nowMs + waitMs, tries: 0 };
      await this.storage.put(COLLECT_KEY, wait);
    }
    await armBy(this.storage, wait.until);
    return { ok: true };
  }

  // Called once a card or batch was delivered, or is not needed any more.
  async poolRelease(keys, batch) {
    for (const key of keys) {
      const cur = await this.storage.get(POOL_PREFIX + key);
      if (cur) await this.storage.put(POOL_PREFIX + key, { ...cur, card: undefined, batch });
    }
    return { ok: true };
  }

  async collectDue(nowMs) {
    const wait = await this.storage.get(COLLECT_KEY);
    if (!wait) return { due: false };
    if (nowMs < wait.until) {
      await armBy(this.storage, wait.until);
      return { due: false };
    }
    const cards = (await this.poolList(Math.floor(nowMs / 1000))).filter((it) => it.card).map((it) => it.card);
    return { due: true, cards };
  }

  // Cards that are still held were not delivered, or arrived during the delivery. Try them again, ever later.
  async collectEnd(nowMs) {
    const held = (await this.poolList(Math.floor(nowMs / 1000))).some((it) => it.card);
    if (!held) {
      await this.storage.delete(COLLECT_KEY);
      return { ok: true };
    }
    const tries = ((await this.storage.get(COLLECT_KEY))?.tries || 0) + 1;
    const until = nowMs + Math.min(tries, 60) * 60_000;
    await this.storage.put(COLLECT_KEY, { until, tries });
    await armBy(this.storage, until);
    return { ok: true };
  }

  async poolSetMsg(key, head, messageId, chatId) {
    const cur = await this.storage.get(POOL_PREFIX + key);
    if (!cur || cur.head !== head) return { ok: false };
    await this.storage.put(POOL_PREFIX + key, { ...cur, single_msg: messageId, single_chat: chatId });
    return { ok: true };
  }

  async poolRemove(keys, heads) {
    for (const [index, key] of (keys || []).entries()) {
      if (heads && (await this.storage.get(POOL_PREFIX + key))?.head !== heads[index]) continue;
      await this.storage.delete(POOL_PREFIX + key);
    }
    return { ok: true };
  }

  async poolMarkSkipped(key, head, item) {
    const cur = await this.storage.get(POOL_PREFIX + key);
    const base = cur && cur.head === head ? cur : { ...(item || {}), key, head };
    await this.storage.put(POOL_PREFIX + key, { ...base, skip: true });
    return { ok: true };
  }

  // ---- batches ----
  async batchActive(nowSec) {
    const id = await this.storage.get(ACTIVE_KEY);
    if (!id) return { ok: true, batch: null };
    const b = await this.storage.get(BATCH_PREFIX + id);
    if (!b || b.used || nowSec > b.exp || b.items.every(it => it.skipped)) {
      await this.storage.delete(ACTIVE_KEY);
      return { ok: true, batch: null };
    }
    return { ok: true, batch: b };
  }

  async batchCreate(batch, nowSec) {
    if (!batch || !/^[0-9a-f]{12}$/.test(String(batch.id || ""))) return { ok: false, error: "bad_batch" };
    const items = (batch.items || []).filter(i => !i.skipped).slice(0, MAX_BATCH_ITEMS);
    if (!items.length) return { ok: false, error: "empty" };
    const rec = { id: batch.id, ver: 1, items, exp: batch.exp, used: false, created: nowSec };
    await this.storage.put(BATCH_PREFIX + rec.id, rec);
    if (!batch.daily) await this.storage.put(ACTIVE_KEY, rec.id);
    const all = await this.storage.list({ prefix: BATCH_PREFIX });
    for (const [k, v] of all) {
      if (v && v.id !== rec.id && nowSec > (v.exp || 0) + USED_RETENTION_SEC) await this.storage.delete(k);
    }
    return { ok: true, batch: rec };
  }

  async batchGet(id, nowSec) {
    const b = await this.storage.get(BATCH_PREFIX + id);
    if (!b) return { ok: false, error: "not_found" };
    if (b.used) return { ok: false, error: "used", batch: b };
    if (nowSec > b.exp) return { ok: false, error: "expired", batch: b };
    return { ok: true, batch: b };
  }

  async batchUpsert(id, items, nowSec) {
    const got = await this.batchGet(id, nowSec);
    if (!got.ok) return got;
    const b = { ...got.batch, items: got.batch.items.map((i) => ({ ...i })) };
    let changed = false;
    for (const it of items || []) {
      const idx = b.items.findIndex((x) => x.key === it.key);
      if (idx >= 0) {
        const cur = b.items[idx];
        const same = cur.head === it.head;
        if (same && (cur.deploy || !it.deploy)) continue; // unchanged, and a skipped item stays skipped for that head
        b.items[idx] = same ? { ...cur, deploy: true } : { ...it, skipped: false };
        changed = true;
      } else if (b.items.length < MAX_BATCH_ITEMS) {
        b.items.push({ ...it, skipped: false });
        changed = true;
      }
    }
    if (changed) {
      b.ver += 1;
      await this.storage.put(BATCH_PREFIX + id, b);
    }
    return { ok: true, batch: b, changed };
  }

  async batchSetMsg(id, chatId, messageId, quiet) {
    const b = await this.storage.get(BATCH_PREFIX + id);
    if (!b) return { ok: false, error: "not_found" };
    const batch = { ...b, chat_id: chatId, message_id: messageId, quiet: !!quiet };
    await this.storage.put(BATCH_PREFIX + id, batch);
    return { ok: true, batch };
  }

  async batchSkip(id, index, ver, nowSec) {
    const got = await this.batchGet(id, nowSec);
    if (!got.ok) return got;
    const b = got.batch;
    if (b.ver !== ver) return { ok: false, error: "stale_ver", batch: b };
    const it = b.items[index];
    if (!it) return { ok: false, error: "bad_index", batch: b };
    const next = { ...b, ver: b.ver + 1, items: b.items.map((x, i) => (i === index ? { ...x, skipped: true } : x)) };
    await this.storage.put(BATCH_PREFIX + id, next);
    await this.poolMarkSkipped(it.key, it.head, it);
    return { ok: true, batch: next, item: it };
  }

  // Atomically marks the batch used. Only the first caller with the current version gets the items.
  async batchClaim(id, ver, nowSec) {
    const got = await this.batchGet(id, nowSec);
    if (!got.ok) return got;
    const b = got.batch;
    if (b.ver !== ver) return { ok: false, error: "stale_ver", batch: b };
    const used = { ...b, used: true, used_at: nowSec };
    await this.storage.put(BATCH_PREFIX + id, used);
    const active = await this.storage.get(ACTIVE_KEY);
    if (active === id) await this.storage.delete(ACTIVE_KEY);
    return { ok: true, batch: used, items: b.items.filter((i) => !i.skipped) };
  }
}

// JSON RPC over fetch. Batches share one object. Each deployment run has its own queue.
export class ApprovalBatchStore {
  constructor(state, env, fetchImpl = (...args) => fetch(...args)) {
    this.env = env;
    this.fetchImpl = fetchImpl;
    this.core = new BatchStoreCore(state.storage);
  }

  async alarm() {
    const env = this.env;
    // Outside the queue, because the delivery makes calls to this store itself.
    await deliverCollected({ ...env, APPROVAL_BATCH_STORE: this.local() }).catch(() => console.error("collected cards failed"));
    return this.core.run(async () => {
      const storage = this.core.storage;
      const wait = await storage.get("advisory");
      if (wait) return wakeAdvisory(storage, env, wait, Date.now());
      return flushToggles(storage, Date.now(), receipts =>
        tgApi(fetch, env.TELEGRAM_BOT_TOKEN, "sendMessage", {
          chat_id: env.TELEGRAM_CHAT_ID,
          text: toggleSummary(receipts, env.TELEGRAM_LOCALE?.startsWith("zh")),
          disable_web_page_preview: true,
        }));
    });
  }

  // Outside the queue as well: the items of one batch run side by side, each with its own call limit.
  async approveItem({ id, key, locale, nowSec, sourceId }) {
    const item = await this.core.call("batch_claimed_item", { id, key });
    if (!item) return { reason: "api_error" };
    const env = { ...this.env, APPROVAL_BATCH_STORE: this.local() };
    return approveBatchItem(env, item, { locale, nowSec, sourceId, fetchImpl: this.fetchImpl });
  }

  local() {
    return { idFromName: (name) => name, get: () => ({ fetch: (url, init) => this.fetch(new Request(url, init)) }) };
  }

  async fetch(request) {
    let body;
    try { body = await request.json(); } catch { return Response.json({ ok: false, error: "bad_json" }, { status: 400 }); }
    if (body.op === "approve_item") return Response.json(await this.approveItem(body.args));
    if (body.op === "advisory") {
      return Response.json(await this.core.run(() => queueAdvisory(this.core.storage, body.args)));
    }
    if (body.op === "deployment") {
      const result = await this.core.run(() => handleDeployment(this.core.storage, this.env, body.args));
      return Response.json(result);
    }
    if (body.op === "permit") {
      return Response.json(await this.core.run(() => permitTransition(this.core.storage, body.args)));
    }
    return Response.json(await this.core.call(body.op, body.args));
  }
}

// Client used by the router. Returns null when no store is bound (batching disabled, single cards only).
export function batchStoreClient(env, name = "approval-batches") {
  const ns = env?.APPROVAL_BATCH_STORE;
  if (!ns || typeof ns.idFromName !== "function") return null;
  const stub = ns.get(ns.idFromName(name));
  return {
    async call(op, args) {
      const res = await stub.fetch("https://approval-batch-store/rpc", {
        method: "POST",
        body: JSON.stringify({ op, args }),
      });
      if (!res.ok) throw new Error(`batch store ${op}: ${res.status}`);
      return res.json();
    },
  };
}
