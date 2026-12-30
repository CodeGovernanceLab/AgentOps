import test from "node:test";
import assert from "node:assert/strict";
import { dailyBatch, evaluateLiveCi, renderBatchText, buildBatchKeyboard, signBatchCallback } from "../src/batch.js";
import { batchStoreClient } from "../src/batch_store.js";
import { reserveDelivery } from "../src/owner_cards.js";
import { handleTelegramWebhook, signCallback } from "../src/telegram.js";
import { replay, snapshot, webhook } from "./snapshot.mjs";

function batchFixture(t) {
  const w = replay(t, 105);
  const pulls = [w.data.pull, snapshot(322).pull];
  const items = pulls.map(({ number: pr, head, base }) => {
    const repo = base.repo.full_name;
    return { key: repo + "#" + pr, repo, pr, head: head.sha, summary: "Review" };
  });
  const env = w.env;
  env.ALLOWED_OWNERS = items.map(it => it.repo.split("/")[0]).join(" ");
  // Exercise signed PR changes independently of new owner action cards.
  delete env.OWNER_APPROVAL_PATS;
  const store = batchStoreClient(env);
  const nowSec = Math.floor(Date.now() / 1000);
  const approve = i => webhook(env, "pull_request", {
    action: "labeled", label: { name: "owner-approved" }, pull_request: pulls[i], repository: pulls[i].base.repo,
  });
  return { w, items, env, store, nowSec, approve };
}

function completed(msg) {
  assert.equal(msg.method, "editMessageText");
  assert.match(msg.text, /^✅ .*无需操作$/);
  assert.doesNotMatch(msg.text, /待批|最坏情况|未审查|#/);
  assert.deepEqual(msg.reply_markup.inline_keyboard, []);
}

test("separate approvals retire the batch and clear all buttons", async t => {
  const { w, items, store, nowSec, approve } = batchFixture(t);
  const id = "012345abcdef";
  await store.call("batch_create", { batch: { id, exp: nowSec + 600, items }, nowSec });
  await store.call("batch_set_msg", { id, messageId: 10, chatId: "1" });
  await approve(0);
  assert.match(w.telegram.at(-1).text, /1 个 PR 待批/);
  await approve(1);
  completed(w.telegram.at(-1));
  assert.equal(w.telegram.at(-1).message_id, 10);
  assert.equal((await store.call("batch_active", { nowSec })).batch, null);
  assert.equal(w.telegram.filter(m => m.method === "sendMessage").length, 0);
  assert.equal((await store.call("batch_claim", { id, ver: 1, nowSec })).ok, false);
});

test("no empty daily send or revived skipped items in either locale", async t => {
  const { w, items, env, store, nowSec } = batchFixture(t);
  for (const empty of [[], items.map(it => ({ ...it, skipped: true }))]) {
    const batch = { items: empty };
    assert.doesNotMatch(renderBatchText(batch, "en"), /Worst case|ready|#/);
    assert.doesNotMatch(renderBatchText(batch, "zh"), /最坏情况|待批|#/);
    assert.deepEqual((await buildBatchKeyboard(batch, "test", "en", nowSec)).inline_keyboard, []);
    await assert.rejects(dailyBatch(env, store, empty, "zh", nowSec, fetch));
  }
  assert.equal(w.telegram.length, 0);
});

test("approvals during Telegram delivery are applied once its receipt arrives", async t => {
  const { w, items, env, store, nowSec, approve } = batchFixture(t);
  await dailyBatch(env, store, items, "zh", nowSec, async (url, init) => {
    const response = await fetch(url, init);
    if (url.endsWith("/sendMessage")) {
      await approve(0);
      await approve(1);
    }
    return response;
  });
  assert.equal(w.telegram.length, 2);
  completed(w.telegram[1]);
});

async function ownerMessage(env, item, messageId) {
  const delivery = await reserveDelivery(env, { ...item, kind: "decision", title: "Review" });
  await delivery.finish("sent", messageId);
}

test("approval webhook retires a decision tracked only by its Owner receipt", async t => {
  const { w, env, items, approve } = batchFixture(t);
  await ownerMessage(env, items[0], 51);
  await approve(0);
  await approve(0);
  assert.equal(w.telegram.length, 1);
  const edit = w.telegram[0];
  assert.equal(edit.method, "editMessageText");
  assert.equal(edit.message_id, 51);
  assert.match(edit.text, /\nReview\n\n✅ 已批准，等待检查 · [0-9a-f]{7}$/);
  assert.deepEqual(edit.reply_markup.inline_keyboard, []);
});

for (const [op, status] of [["A", "✅ 已批准，等待检查"], ["h", "⚠️ 已暂缓"], ["C", "⚠️ 已关闭（未合并）"]]) {
  test("single " + op + " updates the open batch immediately and retires overlapping cards once", async t => {
    const { w, env, items, store, nowSec, approve } = batchFixture(t);
    const id = "012345abcdef";
    await store.call("batch_create", { batch: { id, exp: nowSec + 600, items }, nowSec });
    await store.call("batch_set_msg", { id, messageId: 10, chatId: "1" });
    const item = items[0], { key, repo, pr, head } = item;
    const text = "🔴 RED · " + repo + "#" + pr + "\nReview";
    for (const [chat_id, message_id] of [["1", 51], ["1", 52], ["other", 53], ["other", 54]]) {
      await store.call("remember", { key, card: { key, head, chat_id, message_id, text } });
    }
    await store.call("pool_add", { item, nowSec });
    await store.call("pool_set_msg", { key, head, chatId: "1", messageId: 53 });
    await ownerMessage(env, item, 52);
    const secret = env.TELEGRAM_WEBHOOK_SECRET;
    const data = await signCallback(secret, op, repo, pr, head, nowSec + 60);
    const message = { message_id: 51, chat: { id: 1 }, text };
    await handleTelegramWebhook(new Request("https://router.example/telegram", {
      method: "POST", headers: { "x-telegram-bot-api-secret-token": secret },
      body: JSON.stringify({ callback_query: { id: "cb", from: { id: 2 }, data, message } }),
    }), { ...env, OWNER_APPROVAL_PAT: "read-test" }, fetch, nowSec);
    assert.equal(w.writes.length, 1);
    const edits = w.telegram.filter(m => m.method === "editMessageText");
    assert.deepEqual(edits.map(m => m.message_id).sort(), [10, 51, 52, 53]);
    assert.ok(edits.every(m => String(m.chat_id) === "1" && m.text.includes(status)));
    assert.ok(edits.find(m => m.message_id === 10).text.includes("1 个 PR 待批"));
    const { batch } = await store.call("batch_get", { id, nowSec });
    assert.equal(batch.items[0].skipped, true);
    assert.equal(batch.items[0].status, status);
    assert.equal(batch.ver, 2);
    if (op === "A") {
      const count = w.telegram.length;
      await approve(0);
      assert.equal(w.telegram.length, count);
      assert.equal((await store.call("batch_get", { id, nowSec })).batch.ver, 2);
      await webhook(env, "pull_request", { repository: w.data.pull.base.repo, action: "closed",
        pull_request: { ...w.data.pull, merged: true } });
      assert.match(w.telegram.at(-1).text, /已合并/);
    }
  });
}

test("batch edit failure leaves later approvals intact and skipped or failed singles untouched", async t => {
  const { w, env, store, nowSec } = batchFixture(t);
  const repo = "org/app", id = "012345abcdef", secret = env.TELEGRAM_WEBHOOK_SECRET;
  const items = [1, 2, 3, 4].map(pr => ({
    key: repo + "#" + pr, repo, pr, head: String(pr).repeat(40), summary: "Review " + pr,
  }));
  env.ALLOWED_OWNERS = "org";
  env.OWNER_APPROVAL_PAT = "read-test";
  await store.call("batch_create", { batch: { id, exp: nowSec + 600, items }, nowSec });
  await store.call("batch_set_msg", { id, messageId: 10, chatId: "1" });
  for (const { key, head, pr } of items) {
    const card = { key, head, text: "🔴 RED · app #" + pr + "\nReview " + pr, chat_id: "1", message_id: 50 + pr };
    await store.call("remember", { key, card });
    await store.call("remember", { key, card: { ...card, message_id: 60 + pr, head: head.slice(0, 39) + "a" } });
  }
  const writes = [];
  const network = globalThis.fetch;
  const request = async (url, init) => {
    const { hostname, pathname } = new URL(url);
    if (hostname === "api.telegram.org") {
      const res = await network(url, init);
      if (JSON.parse(init.body).message_id === 51) return new Response(null, { status: 400 });
      return res;
    }
    const pr = Number(pathname.match(/(?:pulls|issues)\/(\d+)/)?.[1]);
    if (pathname.endsWith("/labels")) {
      writes.push(pr);
      return Response.json([], { status: pr === 4 ? 403 : 200 });
    }
    if (pathname.endsWith("/comments")) return Response.json([]);
    if (pathname.endsWith("/check-runs")) return Response.json({ check_runs: [] });
    if (pathname.endsWith("/status")) return Response.json({ statuses: [{ context: "test", state: "success" }] });
    return Response.json({ state: "open", head: { sha: pr === 3 ? "f".repeat(40) : items[pr - 1].head } });
  };
  t.mock.method(globalThis, "fetch", request);
  const data = await signBatchCallback(secret, "A", id, 1, nowSec + 60);
  const message = { message_id: 10, chat: { id: 1 } };
  await handleTelegramWebhook(new Request("https://router.example/telegram", {
    method: "POST", headers: { "x-telegram-bot-api-secret-token": secret },
    body: JSON.stringify({ callback_query: { id: "cb", from: { id: 2 }, data, message } }),
  }), env, request, nowSec);
  assert.deepEqual(writes, [1, 2, 4]);
  const edits = w.telegram.filter(m => m.method === "editMessageText");
  assert.deepEqual(edits.map(m => m.message_id), [51, 52, 10]);
  assert.equal(edits[1].text, "🔴 RED · app #2\nReview 2\n\n✅ 已在批量中批准，等待检查");
  assert.match(edits[2].text, /已批准 2\/4 项/);
});

test("evaluateLiveCi ignores approval gates, fails closed on pending, failing, truncated or empty CI", () => {
  const ok = { total_count: 1, check_runs: [{ id: 1, name: "tests", status: "completed", conclusion: "success" }] };
  const gateOnly = { total_count: 1, check_runs: [{ id: 1, name: "Risk-Gate", status: "completed", conclusion: "failure" }] };
  const st = { total_count: 0, statuses: [] };
  assert.equal(evaluateLiveCi(ok, st), true);
  assert.equal(evaluateLiveCi(gateOnly, st), false, "no real CI evidence");
  assert.equal(evaluateLiveCi({ total_count: 1, check_runs: [{ id: 1, name: "tests", status: "in_progress" }] }, st), false);
  assert.equal(evaluateLiveCi({ total_count: 1, check_runs: [{ id: 1, name: "tests", status: "completed", conclusion: "failure" }] }, st), false);
  assert.equal(evaluateLiveCi({ total_count: 150, check_runs: ok.check_runs }, st), false);
  assert.equal(evaluateLiveCi(ok, { total_count: 1, statuses: [{ context: "ai-review", state: "pending" }] }), false);
  assert.equal(evaluateLiveCi(ok, { total_count: 1, statuses: [{ context: "risk-gate", state: "pending", description: "needs owner-approved" }] }), true);
  // A later passing rerun supersedes an earlier failure of the same check.
  assert.equal(evaluateLiveCi({ total_count: 2, check_runs: [
    { id: 1, name: "tests", status: "completed", conclusion: "failure" },
    { id: 2, name: "tests", status: "completed", conclusion: "success" },
  ] }, st), true);
});
