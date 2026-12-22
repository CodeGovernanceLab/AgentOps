import test from "node:test";
import assert from "node:assert/strict";
import { expiredAsCancel, restoredText } from "../src/expired_confirm.js";
import { BatchStoreCore } from "../src/batch_store.js";
import { signBatchCallback } from "../src/batch.js";
import { buildInitialKeyboard, handleTelegramWebhook } from "../src/telegram.js";

const NOW = 1_750_000_000;
const SECRET = "tg-secret-token";
const HEAD = "a".repeat(40);
const REPO = "acme/app";
const LATE = 301;
const ENV = {
  ALLOWED_OWNERS: "acme", TELEGRAM_BOT_TOKEN: "bot", TELEGRAM_CHAT_ID: "1", TELEGRAM_OWNER_USER_ID: "2",
  TELEGRAM_WEBHOOK_SECRET: SECRET, TELEGRAM_LOCALE: "zh", OWNER_APPROVAL_PAT_ACME: "mock",
};

function world(live = {}) {
  const calls = [];
  const fetchImpl = async (url, init = {}) => {
    const method = init.method || "GET";
    calls.push({ url: String(url), method, body: init.body ? JSON.parse(init.body) : null });
    if (String(url).startsWith("https://api.telegram.org/")) return Response.json({ ok: true, result: { message_id: 9 } });
    if (method === "GET") return Response.json({ state: "open", head: { sha: HEAD }, labels: [], ...live });
    return Response.json({});
  };
  const last = name => calls.filter(c => c.url.endsWith("/" + name)).at(-1)?.body;
  const writes = () => calls.filter(c => c.url.includes("api.github.com") && c.method !== "GET");
  const tap = (env, data, nowSec, message) => handleTelegramWebhook(new Request("https://router.example/telegram", {
    method: "POST", headers: { "x-telegram-bot-api-secret-token": SECRET },
    body: JSON.stringify({ callback_query: { id: "cb", from: { id: 2 }, data, message: { message_id: 9, chat: { id: 1 }, ...message } } }),
  }), env, fetchImpl, nowSec);
  return { calls, last, writes, tap };
}

test("only a signed, recent confirmation becomes a cancel, and the action is dropped", () => {
  const expired = op => ({ ok: false, error: "expired", op, expSec: NOW, headRef: "abc" });
  for (const op of ["A", "C", "R", "x"]) {
    const got = expiredAsCancel(expired(op), NOW + 1);
    assert.deepEqual(got, { ok: true, op: "x", expSec: NOW, headRef: "abc", restored: true });
  }
  assert.equal(expiredAsCancel(expired("A"), NOW + 72 * 3600 + 1), null);
  for (const op of ["a", "c", "r", "h", "s0"]) assert.equal(expiredAsCancel(expired(op), NOW + 1), null, op);
  assert.equal(expiredAsCancel({ ok: false, error: "bad_token" }, NOW), null);
  assert.equal(expiredAsCancel({ ok: false, error: "expired", op: "A" }, NOW), null, "no expiry, no restore");
  assert.equal(expiredAsCancel({ ok: true, op: "A", expSec: NOW }, NOW), null);
  assert.notEqual(restoredText("zh"), restoredText("en"));
});

async function singleCard(first) {
  const url = `https://github.com/${REPO}/pull/7`;
  const kb = await buildInitialKeyboard({ isPr: true, meta: { repo: REPO, pr: 7, head_sha: HEAD }, url, canApprove: true, locale: "zh" }, SECRET, NOW);
  const text = "🔴 高风险 · app #7\nfix: something";
  const w = world();
  await w.tap(ENV, kb.inline_keyboard[0][first].callback_data, NOW, { text, reply_markup: kb });
  return { w, text, confirm: w.last("editMessageText") };
}

for (const [name, first, button] of [["approve", 0, 0], ["close", 2, 0], ["cancel", 0, 1]]) {
  test(`single card: a late ${name} tap writes nothing and restores a working card`, async () => {
    const { text, confirm } = await singleCard(first);
    const late = world();
    await late.tap(ENV, confirm.reply_markup.inline_keyboard[0][button].callback_data, NOW + LATE, confirm);
    assert.deepEqual(late.writes(), []);
    const restored = late.last("editMessageText");
    assert.equal(restored.text, text);
    assert.equal(late.last("answerCallbackQuery").text, restoredText("zh"));
    // The restored button still needs both steps.
    const again = world();
    await again.tap(ENV, restored.reply_markup.inline_keyboard[0][0].callback_data, NOW + LATE + 5, restored);
    assert.deepEqual(again.writes(), []);
    const second = again.last("editMessageText");
    await again.tap(ENV, second.reply_markup.inline_keyboard[0][0].callback_data, NOW + LATE + 9, second);
    assert.deepEqual(again.writes().map(c => c.body), [{ labels: ["owner-approved"] }]);
  });
}

test("single card: a late tap after a new commit or a close does not restore the buttons", async () => {
  const { confirm } = await singleCard(0);
  for (const live of [{ head: { sha: "b".repeat(40) } }, { state: "closed", merged: true }]) {
    const w = world(live);
    await w.tap(ENV, confirm.reply_markup.inline_keyboard[0][0].callback_data, NOW + LATE, confirm);
    assert.deepEqual(w.writes(), []);
    assert.deepEqual(w.last("editMessageText").reply_markup.inline_keyboard, []);
  }
});

function batchEnv() {
  const m = new Map();
  const core = new BatchStoreCore({
    get: async k => structuredClone(m.get(k)), put: async (k, v) => { m.set(k, structuredClone(v)); },
    delete: async k => { m.delete(k); }, list: async ({ prefix }) => new Map([...m].filter(([k]) => k.startsWith(prefix))),
  });
  const stub = { fetch: async (_url, init) => { const { op, args } = JSON.parse(init.body); return Response.json(await core.call(op, args)); } };
  return { env: { ...ENV, APPROVAL_BATCH_STORE: { idFromName: n => n, get: () => stub } }, core };
}

test("batch card: late confirm and cancel restore the list; used and expired batches do not", async () => {
  const id = "0123456789ab";
  const items = [7, 8].map(pr => ({ key: `${REPO}#${pr}`, repo: REPO, pr, head: HEAD, summary: `PR ${pr}`, risk: "bounded" }));
  const { env, core } = batchEnv();
  await core.call("batch_create", { batch: { id, items, exp: NOW + 72 * 3600 }, nowSec: NOW });
  for (const op of ["A", "x"]) {
    const w = world();
    await w.tap(env, await signBatchCallback(SECRET, op, id, 1, NOW + 300), NOW + LATE, { text: "batch" });
    assert.deepEqual(w.writes(), []);
    assert.match(w.last("editMessageText").text, /批量审批 · 2 个 PR 待批/);
    assert.match(w.last("editMessageText").reply_markup.inline_keyboard.at(-1)[0].text, /全部批准 2 个/);
    assert.equal(w.last("answerCallbackQuery").text, restoredText("zh"));
  }
  const gone = world();
  await gone.tap(env, await signBatchCallback(SECRET, "A", id, 1, NOW + 300), NOW + 72 * 3600 + 1, { text: "batch" });
  assert.equal(gone.last("editMessageText"), undefined);
  assert.match(gone.last("answerCallbackQuery").text, /已过期/);
  assert.equal((await core.call("batch_claim", { id, ver: 1, nowSec: NOW + 10 })).ok, true, "a late tap leaves the batch unused");
  const used = world();
  await used.tap(env, await signBatchCallback(SECRET, "A", id, 1, NOW + 300), NOW + LATE, { text: "batch" });
  assert.deepEqual(used.writes(), []);
  assert.match(used.last("answerCallbackQuery").text, /已经处理过/);
});
