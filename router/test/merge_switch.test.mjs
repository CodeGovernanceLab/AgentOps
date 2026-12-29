import test from "node:test";
import assert from "node:assert/strict";
import { generateKeyPairSync } from "node:crypto";
import router, { ApprovalBatchStore, handleTelegramWebhook, hex } from "../src/index.js";
import { scheduledSwitchCard } from "../src/merge_switch.js";

const NOW = 1_800_000_000;
const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048, privateKeyEncoding: { type: "pkcs8", format: "pem" }, publicKeyEncoding: { type: "spki", format: "pem" } });

function setup(locale = "en") {
  const data = new Map();
  const store = new ApprovalBatchStore({ storage: {
    get: async k => data.get(k), put: async (k, v) => { data.set(k, v); }, delete: async k => data.delete(k),
    list: async () => new Map(), setAlarm: async () => {},
  } }, {});
  const env = {
    ALLOWED_OWNERS: "acme", TELEGRAM_BOT_TOKEN: "bot-token", TELEGRAM_CHAT_ID: "1001", TELEGRAM_OWNER_USER_ID: "42",
    TELEGRAM_WEBHOOK_SECRET: "hook", TELEGRAM_LOCALE: locale,
    COORDINATOR_APP_ID: "1", COORDINATOR_PRIVATE_KEY: privateKey, DISPATCH_REPO: "acme/ops",
    APPROVAL_BATCH_STORE: { idFromName: () => "one", get: () => ({ fetch: (url, init) => store.fetch(new Request(url, init)) }) },
  };
  const calls = [];
  const replies = {};
  const fetchImpl = async (url, init) => {
    const method = String(url).split("/").pop();
    calls.push({ url: String(url), method, body: init.body ? JSON.parse(init.body) : {} });
    const forced = replies[method];
    return forced ? Response.json(forced.body, { status: forced.status }) : Response.json({ ok: true, result: { message_id: 9 } });
  };
  const last = method => calls.filter(c => c.method === method).at(-1)?.body;
  const buttons = () => calls.filter(c => c.body.reply_markup).at(-1).body.reply_markup.inline_keyboard[0].map(b => b.callback_data);
  const tap = (data, at = NOW, from = 42) => handleTelegramWebhook(new Request("https://router.example/telegram", {
    method: "POST", headers: { "x-telegram-bot-api-secret-token": "hook" },
    body: JSON.stringify({ callback_query: { id: "q", data, from: { id: from }, message: { message_id: 9, chat: { id: 1001 }, text: "" } } }),
  }), env, fetchImpl, at);
  return { env, calls, replies, fetchImpl, last, buttons, tap };
}

async function ask(env, { ts = Math.floor(Date.now() / 1000), chat = "1001", key = "bot-token", purpose = "agentops-merge-switch" } = {}) {
  const raw = JSON.stringify({ ts, chat });
  const k = await crypto.subtle.importKey("raw", new TextEncoder().encode(key), { name: "HMAC", hash: "SHA-256" }, false, ["sign"]);
  const mac = hex(await crypto.subtle.sign("HMAC", k, new TextEncoder().encode(`${purpose}\n${raw}`)));
  return router.fetch(new Request("https://router.example/merge-switch", {
    method: "POST", headers: { "x-agentops-digest": "sha256=" + mac }, body: raw,
  }), env);
}
const paused = async env => (await (await ask(env)).json()).paused;

test("one tap stops all merging, going on takes two and starts a sweep", async () => {
  const s = setup();
  await scheduledSwitchCard(s.env, NOW * 1000, s.fetchImpl);
  assert.equal(s.last("pinChatMessage").message_id, 9);
  assert.equal(await paused(s.env), false);

  await s.tap(s.buttons()[0]);
  assert.equal(await paused(s.env), true);
  await s.tap(s.buttons()[0], NOW + 1);
  assert.match(s.last("editMessageText").text, /Valid for 5 minutes/);
  assert.equal(await paused(s.env), true, "the first tap alone changes nothing");
  assert.equal(s.last("dispatches"), undefined);
  await s.tap(s.buttons()[0], NOW + 2);
  assert.equal(await paused(s.env), false);
  assert.equal(s.last("dispatches").event_type, "autoland-reconcile");
  assert.equal(s.last("answerCallbackQuery").text, "Automatic merging is on again");
});

test("a late or repeated confirmation keeps merging stopped", async () => {
  const s = setup();
  await scheduledSwitchCard(s.env, NOW * 1000, s.fetchImpl);
  const stop = s.buttons()[0];
  await s.tap(stop);
  await s.tap(s.buttons()[0]);
  const confirm = s.buttons()[0];
  await s.tap(confirm, NOW + 301);
  assert.match(s.last("editMessageText").text, /stopped/);
  assert.equal(s.last("answerCallbackQuery").show_alert, true);
  assert.equal(await paused(s.env), true);
  await s.tap(s.buttons()[0], NOW + 302);
  await s.tap(s.buttons()[1], NOW + 303);
  assert.equal(await paused(s.env), true, "the second button stays stopped");
  await s.tap(stop, NOW + 304);
  assert.equal(await paused(s.env), true, "an old stop button still stops");
});

test("only the Owner's signed buttons and signed questions count", async () => {
  const s = setup();
  await scheduledSwitchCard(s.env, NOW * 1000, s.fetchImpl);
  const stop = s.buttons()[0];
  assert.equal((await s.tap(stop, NOW, 7)).status, 403);
  await s.tap("s1:p:1:0000000000000000");
  assert.equal(await paused(s.env), false);
  assert.equal((await ask(s.env, { key: "other" })).status, 401);
  assert.equal((await ask(s.env, { purpose: "agentops-daily" })).status, 401);
  assert.equal((await ask(s.env, { ts: 1 })).status, 400);
  assert.equal((await ask(s.env, { chat: "5" })).status, 400);
});

test("the message is corrected in place and sent again only when it is gone", async () => {
  const s = setup("zh");
  await scheduledSwitchCard(s.env, NOW * 1000, s.fetchImpl);
  assert.match(s.last("sendMessage").text, /^🟢 自动合并：运行中/);
  const sends = () => s.calls.filter(c => c.method === "sendMessage").length;
  s.replies.editMessageText = { status: 400, body: { ok: false, description: "Bad Request: message is not modified" } };
  await scheduledSwitchCard(s.env, NOW * 1000, s.fetchImpl);
  s.replies.editMessageText = { status: 500, body: {} };
  await scheduledSwitchCard(s.env, NOW * 1000, s.fetchImpl);
  assert.equal(sends(), 1);
  s.replies.editMessageText = { status: 400, body: { ok: false, description: "Bad Request: message to edit not found" } };
  await scheduledSwitchCard(s.env, NOW * 1000, s.fetchImpl);
  assert.equal(sends(), 2);
});

test("without the interactive bot there is no switch", async () => {
  const s = setup();
  delete s.env.TELEGRAM_OWNER_USER_ID;
  await scheduledSwitchCard(s.env, NOW * 1000, s.fetchImpl);
  assert.equal(s.calls.length, 0);
  assert.equal(await paused(s.env), false);
});
