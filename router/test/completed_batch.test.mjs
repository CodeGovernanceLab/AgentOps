import test from "node:test";
import assert from "node:assert/strict";
import { dailyBatch, renderBatchText, buildBatchKeyboard } from "../src/batch.js";
import { batchStoreClient } from "../src/batch_store.js";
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
  assert.match(msg.text, /^✅ .*无需操作。$/);
  assert.doesNotMatch(msg.text, /待你批|最坏情况|未审查|#/);
  assert.deepEqual(msg.reply_markup.inline_keyboard, []);
}

test("separate approvals retire the batch and clear all buttons", async t => {
  const { w, items, store, nowSec, approve } = batchFixture(t);
  const id = "012345abcdef";
  await store.call("batch_create", { batch: { id, exp: nowSec + 600, items }, nowSec });
  await store.call("batch_set_msg", { id, messageId: 10, chatId: "1" });
  await approve(0);
  assert.match(w.telegram.at(-1).text, /1 个 PR 待你批/);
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
    assert.doesNotMatch(renderBatchText(batch, "zh"), /最坏情况|待你批|#/);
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
