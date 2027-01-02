import test from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import worker from "../src/index.js";
import { remember, updateNotifications } from "../src/notifications.js";
import { reserveDelivery } from "../src/owner_cards.js";
import { buildBatchKeyboard, maybeBatchCard, signBatchCallback, verifyBatchCallback } from "../src/batch.js";
import {
  SECRET, NOW, sha, storeEnv, makeWorld, cardFor, setupTwo, batchMessage, buttons, findBtn, tap, lastEdit, lastAnswer,
} from "./batch_world.mjs";

test("batch happy path: second READY card forms ONE batch card; two-step confirm approves every item", async () => {
  const { world, env, o1, o2 } = await setupTwo();
  assert.equal(o1.handled, false, "first READY PR still gets today's single card");
  assert.equal(o2.handled, true);
  const sends = world.tg.filter(([m]) => m === "sendMessage");
  assert.equal(sends.length, 1);
  const msg = sends[0][1];
  assert.match(msg.text, /Batch approval · 2 PRs/);
  assert.match(msg.text, /^· app #1 .*Worst case: risk 1 is bounded$/m);
  assert.match(msg.text, /^· app #2 .*Worst case: risk 2 is bounded$/m);
  assert.match(msg.text, /change 1 does a thing/);
  assert.doesNotMatch(msg.text, /acme/);
  assert.equal(msg.reply_markup.inline_keyboard[0][0].url, "https://github.com/acme/app/pull/1");
  // The earlier single card of PR 1 lost its buttons.
  const stripped = world.tg.find(([m]) => m === "editMessageReplyMarkup");
  assert.equal(stripped[1].message_id, 55);
  assert.deepEqual(stripped[1].reply_markup, { inline_keyboard: [] });
  assert.equal(world.writes.length, 0);

  const approveAll = findBtn(msg.reply_markup, /Approve all 2/);
  assert.ok(approveAll);
  assert.ok(findBtn(msg.reply_markup, /Skip app #1/) && findBtn(msg.reply_markup, /Skip app #2/));
  const step2 = await tap(env, world, approveAll.callback_data);
  assert.match(lastEdit(step2.calls).text, /app #1 .* · aaaaaaa\n· app #2 .* · bbbbbbb\nNext step: Confirm all 2 within 5 min/);
  assert.equal(world.writes.length, 0, "step one writes nothing");
  const confirm = findBtn(lastEdit(step2.calls).reply_markup, /Confirm approve 2/);

  const second = cardFor("acme/app", 2, sha("b"));
  await remember(env, second, 56);
  for (const [kind, messageId] of [["decision", 56], ["review", 57], ["update", 58]]) {
    const d = await reserveDelivery(env, { kind, repo: second.repo, pr: 2, head: sha("b"), title: "PR 2" });
    await d.finish("sent", messageId);
  }
  const done = await tap(env, world, confirm.callback_data);
  const edits = done.calls.filter(([m]) => m === "editMessageText").map(([, data]) => data);
  assert.deepEqual(edits.map(e => e.message_id), [55, 56, 57, 58, 101]);
  for (const e of edits.slice(0, -1)) {
    assert.match(e.text, /^.*app #(\d)\nPR \1\n\n✅ Approved in batch, awaiting checks$/);
    assert.deepEqual(e.reply_markup.inline_keyboard, []);
  }
  const count = world.tg.length;
  await updateNotifications("pull_request", { action: "labeled", label: { name: "owner-approved" },
    repository: { full_name: second.repo }, pull_request: { number: 2, head: { sha: sha("b") } } }, env, world.fetchImpl);
  assert.equal(world.tg.length, count);
  assert.deepEqual(world.writes.map((w) => [w.repo, w.pr, w.labels]), [
    ["acme/app", 1, ["owner-approved"]],
    ["acme/app", 2, ["owner-approved"]],
  ]);
  assert.ok(world.writes.every((w) => w.auth === "Bearer acme-pat"));
  const text = lastEdit(done.calls).text;
  assert.match(text, /app #1 Approved · aaaaaaa/);
  assert.match(text, /app #2 Approved · bbbbbbb/);
  assert.deepEqual(lastEdit(done.calls).reply_markup, { inline_keyboard: [] });
});

test("stale head, hold, closed and non-green items are skipped and reported; the rest are still approved", async () => {
  const { world, env } = await setupTwo();
  world.addPr("acme/app", 3, { head: sha("c") });
  world.addPr("acme/app", 4, { head: sha("d") });
  for (const [n, h] of [[3, "c"], [4, "d"]]) {
    await maybeBatchCard(env, cardFor("acme/app", n, sha(h)), { fetchImpl: world.fetchImpl, nowSec: NOW + 2, locale: "en" });
  }
  const upd = world.tg.filter(([m]) => m === "editMessageText").at(-1)[1];
  assert.match(upd.text, /4 PRs/);
  const approveAll = findBtn(upd.reply_markup, /Approve all 4/);
  const step2 = await tap(env, world, approveAll.callback_data);
  const confirm = findBtn(lastEdit(step2.calls).reply_markup, /Confirm approve 4/);

  world.prs.get("acme/app#1").head = sha("f"); // new push after the card
  world.prs.get("acme/app#2").labels.push("do-not-merge/hold");
  world.prs.get("acme/app#3").state = "closed";
  world.prs.get("acme/app#4").ci = "red";
  const done = await tap(env, world, confirm.callback_data);
  assert.equal(world.writes.length, 0);
  assert.deepEqual(done.calls.filter(([m]) => m === "editMessageText").map(([, e]) => e.message_id), [101]);
  const text = lastEdit(done.calls).text;
  assert.match(text, /app #1 Skipped: head changed/);
  assert.match(text, /app #2 Skipped: on hold/);
  assert.match(text, /app #3 Skipped: Closed: without merging/);
  assert.match(text, /app #4 Skipped: CI is not green\nStatus: No PRs approved$/);

  // Mixed outcome in a fresh batch: only the valid one is written.
  const w2 = await setupTwo();
  const a2 = findBtn(batchMessage(w2.world).reply_markup, /Approve all 2/);
  const s2 = await tap(w2.env, w2.world, a2.callback_data);
  const c2 = findBtn(lastEdit(s2.calls).reply_markup, /Confirm/);
  w2.world.prs.get("acme/app#2").labels.push("do-not-merge/hold");
  await tap(w2.env, w2.world, c2.callback_data);
  assert.deepEqual(w2.world.writes.map((w) => w.pr), [1]);
});

test("each item is validated again after the confirmation (no approval on data that went stale)", async () => {
  const { world, env } = await setupTwo();
  const a = findBtn(batchMessage(world).reply_markup, /Approve all 2/);
  const s = await tap(env, world, a.callback_data);
  const c = findBtn(lastEdit(s.calls).reply_markup, /Confirm/);
  // PR 2 gets a hold after the Owner saw the list.
  world.prs.get("acme/app#2").labels.push("do-not-merge/hold");
  const done = await tap(env, world, c.callback_data);
  assert.deepEqual(world.writes.map((w) => w.pr), [1]);
  assert.match(lastEdit(done.calls).text, /app #2 Skipped: on hold/);
});

test("a full batch: each item has its own request, and one that breaks off gets a new card", async () => {
  const world = makeWorld();
  const env = storeEnv(world);
  const prs = [1, 2, 3, 4, 5, 6, 7, 8];
  for (const n of prs) {
    world.addPr("acme/app", n, { head: sha(String(n)) });
    const res = await maybeBatchCard(env, cardFor("acme/app", n, sha(String(n))), { fetchImpl: world.fetchImpl, nowSec: NOW, locale: "en" });
    await res.afterSend?.(50);
  }
  const ns = env.APPROVAL_BATCH_STORE;
  const stub = ns.get();
  const items = [];
  ns.get = () => ({ fetch: (url, init) => {
    const { op, args } = JSON.parse(init.body);
    if (op !== "approve_item") return stub.fetch(url, init);
    items.push(args.key);
    return args.key === "acme/app#5" ? Promise.reject(new Error("too many subrequests")) : stub.fetch(url, init);
  } });
  const direct = [];
  const only = { ...world, fetchImpl: (url, init) => { direct.push(String(url)); return world.fetchImpl(url, init); } };
  const s1 = await tap(env, only, findBtn([...world.tg].reverse().find(([, b]) => /8 PRs/.test(b.text))[1].reply_markup, /Approve all 8/).callback_data);
  const done = await tap(env, only, findBtn(lastEdit(s1.calls).reply_markup, /Confirm/).callback_data);
  assert.equal(items.length, 8);
  assert.ok(direct.every((url) => url.startsWith("https://api.telegram.org/")), "the tap itself makes no GitHub calls");
  assert.deepEqual(world.writes.map((w) => w.pr).sort(), prs.filter((n) => n !== 5));
  assert.match(lastEdit(done.calls).text, /app #5 Skipped/);
  assert.match(done.calls.find(([m]) => m === "sendMessage")[1].text, /1 PR/);
});

test("the store approves only items of a confirmed batch", async () => {
  const { world, env } = await setupTwo();
  const id = [...env.APPROVAL_BATCH_STORE.raw.keys()].find((k) => k.startsWith("batch:")).slice(6);
  const call = (key) => env.APPROVAL_BATCH_STORE.get().fetch("https://store/rpc", {
    method: "POST", body: JSON.stringify({ op: "approve_item", args: { id, key, locale: "en", nowSec: NOW } }),
  }).then((r) => r.json());
  assert.deepEqual(await call("acme/app#1"), { reason: "api_error" });
  assert.deepEqual(await call("acme/other#9"), { reason: "api_error" });
  assert.deepEqual(world.writes, []);
});

for (const [what, bad, good, why] of [["GitHub refused", { refuse: 500 }, { refuse: 0 }, "approval write failed"],
  ["without access of the token", { refuse: 404 }, { refuse: 0 }, "the approval token does not cover this repository"],
  ["with a check not green", { ci: "red" }, { ci: "green" }, "CI is not green"]]) test(`an approval ${what} gets a new card that works, the others do not`, async () => {
  const { world, env } = await setupTwo();
  const confirmAll = async (markup) => {
    const s = await tap(env, world, findBtn(markup, /Approve all/).callback_data);
    return tap(env, world, findBtn(lastEdit(s.calls).reply_markup, /Confirm/).callback_data);
  };
  Object.assign(world.prs.get("acme/app#2"), bad);
  const first = await confirmAll(batchMessage(world).reply_markup);
  assert.match(lastEdit(first.calls).text, new RegExp("app #1 Approved[^]*app #2 Skipped: " + why));
  const cards = first.calls.filter(([m]) => m === "sendMessage");
  assert.equal(cards.length, 1);
  assert.match(cards[0][1].text, /1 PR/);
  assert.doesNotMatch(cards[0][1].text, /app #1 /);
  Object.assign(world.prs.get("acme/app#2"), good);
  const second = await confirmAll(cards[0][1].reply_markup);
  assert.deepEqual(world.writes.map((w) => w.pr), [1, 2]);
  assert.equal(second.calls.filter(([m]) => m === "sendMessage").length, 0);
});

test("replay and concurrent double confirm approve at most once", async () => {
  const { world, env } = await setupTwo();
  const a = findBtn(batchMessage(world).reply_markup, /Approve all 2/);
  const s = await tap(env, world, a.callback_data);
  const c = findBtn(lastEdit(s.calls).reply_markup, /Confirm/);
  const [r1, r2] = await Promise.all([
    tap(env, world, c.callback_data),
    tap(env, world, c.callback_data),
  ]);
  assert.equal(world.writes.length, 2, "one write per item, not four");
  const answers = [lastAnswer(r1.calls), lastAnswer(r2.calls)].map((x) => x.text);
  assert.equal(answers.filter((t) => /already used/.test(t)).length, 1);
  // Later replay of the same confirm and of the original Approve-all button.
  const again = await tap(env, world, c.callback_data, { nowSec: NOW + 20 });
  assert.match(lastAnswer(again.calls).text, /already used/);
  const again2 = await tap(env, world, a.callback_data, { nowSec: NOW + 20 });
  assert.match(lastAnswer(again2.calls).text, /already used/);
  assert.equal(world.writes.length, 2);
});

test("callback_data stays within Telegram's 64-byte limit and is signed", async () => {
  const { world } = await setupTwo();
  const all = buttons(batchMessage(world).reply_markup);
  assert.ok(all.length >= 3);
  for (const b of all) assert.ok(Buffer.byteLength(b.callback_data) <= 64, b.callback_data);
  // Worst case: max version, 8-item skip index, far expiry.
  const worst = await signBatchCallback(SECRET, "s7", "f".repeat(12), 99999, 4_000_000_000);
  assert.ok(Buffer.byteLength(worst) <= 64, worst);
  // Tampering: id, op and expiry are covered by the MAC.
  const good = await signBatchCallback(SECRET, "a", "0123456789ab", 1, NOW + 100);
  assert.equal((await verifyBatchCallback(SECRET, good, NOW)).ok, true);
  for (const bad of [good.replace(":a:", ":A:"), good.replace("0123456789ab", "0123456789ac"), good.replace(/:[0-9a-z]+:([0-9a-f]{16})$/, ":zzzzzz:$1")]) {
    assert.equal((await verifyBatchCallback(SECRET, bad, NOW)).ok, false, bad);
  }
  assert.equal((await verifyBatchCallback("other", good, NOW)).ok, false);
});

test("expired token and expired stored batch approve nothing", async () => {
  const { world, env } = await setupTwo();
  const a = findBtn(batchMessage(world).reply_markup, /Approve all 2/);
  const late = await tap(env, world, a.callback_data, { nowSec: NOW + 72 * 3600 + 10 });
  assert.match(lastAnswer(late.calls).text, /expired/i);

  // A confirm token with a far expiry cannot outlive the stored batch.
  const forged = await signBatchCallback(SECRET, "A", [...env.APPROVAL_BATCH_STORE.raw.keys()].find((k) => k.startsWith("batch:")).slice(6), 1, NOW + 10 * 24 * 3600);
  const res = await tap(env, world, forged, { nowSec: NOW + 72 * 3600 + 10 });
  assert.match(lastAnswer(res.calls).text, /expired/i);
  assert.equal(world.writes.length, 0);
});

test("a single READY PR keeps today's single card and no batch is created", async () => {
  const world = makeWorld();
  world.addPr("acme/app", 1);
  const env = storeEnv(world);
  const out = await maybeBatchCard(env, cardFor("acme/app", 1, sha("a")), { fetchImpl: world.fetchImpl, nowSec: NOW, locale: "en" });
  assert.equal(out.handled, false);
  assert.equal(world.tg.filter(([m]) => m === "sendMessage").length, 0);
  assert.ok([...env.APPROVAL_BATCH_STORE.raw.keys()].every((k) => !k.startsWith("batch:")));

  // End to end through the webhook handler: one card with the usual Approve & Merge button.
  const tgBodies = [];
  const orig = globalThis.fetch;
  globalThis.fetch = async (url, init = {}) => {
    if (String(url).startsWith("https://api.telegram.org/")) {
      tgBodies.push([String(url).split("/").pop(), JSON.parse(init.body)]);
      return new Response(JSON.stringify({ ok: true, result: { message_id: 7 } }), { status: 200 });
    }
    return world.fetchImpl(url, init);
  };
  try {
    const wh = { ...env, WEBHOOK_SECRET: "gh-secret", COORDINATOR_LOGIN: "agentops-coordinator", BUILDER_LOGIN: "builder[bot]" };
    // Build raw comment bodies directly (cardFor only returns the parsed payload).
    const raw = (n, head) => [
      `@boss needs a human: touches production deploy workflow for PR ${n}.`, "", "**Owner Decision Card**",
      "- **Notification tier**: RED", `- **Independent diff brief**: change ${n} does a thing; risk ${n} is bounded; ok`,
      "- **CI checks**: 4 passed, 0 failed",
      "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges.", "",
      `<!-- agentops-decision {"ci_passed":true,"deploy":false,"head_sha":"${head}","pr":${n},"repo":"acme/app","tier":"RED","urgency":"immediate"} -->`,
    ].join("\n");
    const post = async (n, head) => {
      const body = JSON.stringify({
        action: "created", repository: { full_name: "acme/app", default_branch: "main" },
        issue: { number: n, title: `PR ${n}`, pull_request: {}, html_url: `https://github.com/acme/app/pull/${n}` },
        comment: { user: { login: "agentops-coordinator[bot]", type: "Bot" }, body: raw(n, head) },
      });
      return worker.fetch(new Request("https://router.example/", {
        method: "POST", body,
        headers: { "x-github-event": "issue_comment", "x-hub-signature-256": "sha256=" + createHmac("sha256", "gh-secret").update(body).digest("hex") },
      }), wh);
    };
    // The PR closes between the initial owner lookup and the READY check.
    world.addPr("acme/app", 3, { head: sha("c"), mergeOnRead: 2 });
    await post(3, sha("c"));
    assert.equal(world.prs.get("acme/app#3").reads, 2);
    assert.deepEqual(tgBodies, []);
    await post(1, sha("a"));
    const sends1 = tgBodies.filter(([m]) => m === "sendMessage");
    assert.equal(sends1.length, 1);
    assert.match(sends1[0][1].text, /· app #1/);
    assert.ok(findBtn(sends1[0][1].reply_markup, /Approve & Merge/));
    // The second READY card turns into the batch card instead of another single card.
    world.addPr("acme/app", 2, { head: sha("b") });
    await post(2, sha("b"));
    const sends2 = tgBodies.filter(([m]) => m === "sendMessage");
    assert.equal(sends2.length, 2);
    assert.match(sends2[1][1].text, /Batch approval · 2 PRs/);
    assert.equal(findBtn(sends2[1][1].reply_markup, /Approve & Merge/), undefined);
  } finally {
    globalThis.fetch = orig;
  }
});

test("PRs that are not READY (hold, red CI, no store/PAT) never join a batch", async () => {
  for (const [label, prep, extra] of [
    ["hold", (w) => w.prs.get("acme/app#2").labels.push("do-not-merge/hold"), {}],
    ["red CI", (w) => { w.prs.get("acme/app#2").ci = "red"; }, {}],
    ["already approved", (w) => w.prs.get("acme/app#2").labels.push("owner-approved"), {}],
    ["no store", () => {}, { APPROVAL_BATCH_STORE: undefined }],
    ["no PAT", () => {}, { OWNER_APPROVAL_PAT_ACME: "" }],
  ]) {
    const world = makeWorld();
    world.addPr("acme/app", 1);
    world.addPr("acme/app", 2, { head: sha("b") });
    const env = storeEnv(world, extra);
    prep(world);
    await maybeBatchCard(env, cardFor("acme/app", 1, sha("a")), { fetchImpl: world.fetchImpl, nowSec: NOW });
    const out = await maybeBatchCard(env, cardFor("acme/app", 2, sha("b")), { fetchImpl: world.fetchImpl, nowSec: NOW + 1 });
    assert.equal(out.handled, false, label);
    assert.equal(world.tg.filter(([m]) => m === "sendMessage").length, 0, label);
  }
});

test("Skip removes one item from the batch and it is not approved; changed batch invalidates old confirm", async () => {
  const { world, env } = await setupTwo();
  world.addPr("acme/app", 3, { head: sha("c") });
  const first = batchMessage(world);
  const a = findBtn(first.reply_markup, /Approve all 2/);
  const s = await tap(env, world, a.callback_data);
  const staleConfirm = findBtn(lastEdit(s.calls).reply_markup, /Confirm/);
  // A third READY PR joins the same batch card: the older confirm (which showed 2 items) must not work.
  await maybeBatchCard(env, cardFor("acme/app", 3, sha("c")), { fetchImpl: world.fetchImpl, nowSec: NOW + 3, locale: "en" });
  const refreshed = world.tg.filter(([m]) => m === "editMessageText").at(-1)[1];
  assert.match(refreshed.text, /3 PRs/);
  const stale = await tap(env, world, staleConfirm.callback_data);
  assert.match(lastAnswer(stale.calls).text, /batch changed/i);
  assert.equal(world.writes.length, 0);

  const skip2 = findBtn(refreshed.reply_markup, /Skip app #2/);
  const sk = await tap(env, world, skip2.callback_data);
  const afterSkip = lastEdit(sk.calls);
  assert.match(afterSkip.text, /2 PRs/);
  assert.match(afterSkip.text, /app #2 Skipped/);
  const all = findBtn(afterSkip.reply_markup, /Approve all 2/);
  const st = await tap(env, world, all.callback_data);
  const conf = findBtn(lastEdit(st.calls).reply_markup, /Confirm/);
  await tap(env, world, conf.callback_data);
  assert.deepEqual(world.writes.map((w) => w.pr), [1, 3]);
  // The skipped item does not re-enter a new batch for the same head.
  const again = await maybeBatchCard(env, cardFor("acme/app", 2, sha("b")), { fetchImpl: world.fetchImpl, nowSec: NOW + 10, locale: "en" });
  assert.equal(again.handled, false);
});

test("only the configured Owner in the configured chat can use batch buttons; tampered tokens are rejected", async () => {
  const { world, env } = await setupTwo();
  const a = findBtn(batchMessage(world).reply_markup, /Approve all 2/);
  const wrongUser = await tap(env, world, a.callback_data, { from: 9 });
  assert.equal(wrongUser.res.status, 403);
  const wrongChat = await tap(env, world, a.callback_data, { chat: 9 });
  assert.equal(wrongChat.res.status, 403);
  const tampered = await tap(env, world, a.callback_data.replace(":a:", ":A:"));
  assert.match(lastAnswer(tampered.calls).text, /Invalid or tampered/);
  assert.equal(world.writes.length, 0);
});

test("a confirmed item whose org is no longer allowed or has no PAT is skipped, never written", async () => {
  const { world, env } = await setupTwo();
  const a = findBtn(batchMessage(world).reply_markup, /Approve all 2/);
  const s = await tap(env, world, a.callback_data);
  const c = findBtn(lastEdit(s.calls).reply_markup, /Confirm/);
  env.OWNER_APPROVAL_PAT_ACME = "";
  const done = await tap(env, world, c.callback_data);
  assert.equal(world.writes.length, 0);
  assert.match(lastEdit(done.calls).text, /no approval PAT/);
});

test("buildBatchKeyboard offers per-item Skip plus one Approve all button", async () => {
  const batch = { id: "0123456789ab", ver: 3, items: [
    { key: "a/b#1", repo: "a/b", pr: 1, head: sha("1"), skipped: false },
    { key: "a/b#2", repo: "a/b", pr: 2, head: sha("2"), skipped: true },
    { key: "a/b#3", repo: "a/b", pr: 3, head: sha("3"), skipped: false },
  ] };
  const kb = await buildBatchKeyboard(batch, SECRET, "en", NOW);
  assert.deepEqual(buttons(kb).map((b) => b.text), ["Skip b #1", "Skip b #3", "✅ Approve all 2"]);
});

test("B6: a release joins the batch with a note, and one the card did not name is never approved", async () => {
  const marker = (n, head) => `<!-- agentops-decision {"ci_passed":true,"deploy":true,"head_sha":"${head}","pr":${n},"repo":"acme/app","tier":"RED","urgency":"immediate"} -->`;

  // (a) a later release card for an item of the batch adds the note, and an older confirm is refused.
  const a = await setupTwo();
  const oldAll = findBtn(batchMessage(a.world).reply_markup, /Approve all 2/);
  const out = await maybeBatchCard(a.env, cardFor("acme/app", 2, sha("b"), { deploy: true }), { fetchImpl: a.world.fetchImpl, nowSec: NOW + 3, locale: "en" });
  assert.equal(out.handled, true);
  const refreshed = a.world.tg.filter(([m]) => m === "editMessageText").at(-1)[1];
  assert.match(refreshed.text, /app #2 .* · goes live after the merge/);
  assert.doesNotMatch(refreshed.text, /app #1 .*goes live/);
  const stale = await tap(a.env, a.world, oldAll.callback_data);
  assert.match(lastAnswer(stale.calls).text, /batch changed/i);
  a.world.prs.get("acme/app#2").comments = [marker(2, sha("b"))];
  const st = await tap(a.env, a.world, findBtn(refreshed.reply_markup, /Approve all 2/).callback_data);
  assert.match(lastEdit(st.calls).text, /goes live after the merge/);
  await tap(a.env, a.world, findBtn(lastEdit(st.calls).reply_markup, /Confirm/).callback_data);
  assert.deepEqual(a.world.writes.map((w) => w.pr), [1, 2]);

  // (b) a deploy label added after batching is skipped at confirm.
  const b = await setupTwo();
  const s1 = await tap(b.env, b.world, findBtn(batchMessage(b.world).reply_markup, /Approve all 2/).callback_data);
  b.world.prs.get("acme/app#2").labels.push("deploy-prod");
  const d1 = await tap(b.env, b.world, findBtn(lastEdit(s1.calls).reply_markup, /Confirm/).callback_data);
  assert.deepEqual(b.world.writes.map((w) => w.pr), [1]);
  assert.match(lastEdit(d1.calls).text, /app #2 Skipped: merging releases it/);

  // (c) a release marker for the same head is skipped at confirm; one for an older head is ignored.
  const c = await setupTwo();
  const s2 = await tap(c.env, c.world, findBtn(batchMessage(c.world).reply_markup, /Approve all 2/).callback_data);
  c.world.prs.get("acme/app#1").comments = [marker(1, sha("e"))];
  c.world.prs.get("acme/app#2").comments = [marker(2, sha("b"))];
  await tap(c.env, c.world, findBtn(lastEdit(s2.calls).reply_markup, /Confirm/).callback_data);
  assert.deepEqual(c.world.writes.map((w) => w.pr), [1]);

  // (d) the next card adds the note to an item whose release only shows on GitHub.
  const d = await setupTwo();
  d.world.prs.get("acme/app#1").labels.push("deploy-prod");
  d.world.addPr("acme/app", 3, { head: sha("c") });
  await maybeBatchCard(d.env, cardFor("acme/app", 3, sha("c")), { fetchImpl: d.world.fetchImpl, nowSec: NOW + 2, locale: "en" });
  assert.match(d.world.tg.filter(([m]) => m === "editMessageText").at(-1)[1].text, /app #1 .* · goes live after the merge/);
});

test("signed daily digest batches current RED and escalated YELLOW only, with mandatory checks", async () => {
  const world = makeWorld();
  const env = storeEnv(world);
  const items = [1, 2, 3, 4].map(n => {
    const head_sha = sha(String(n));
    world.addPr("acme/app", n, { head: head_sha, labels: ["needs-human"], state: n === 3 ? "closed" : "open" });
    return { repo: "acme/app", number: n, head_sha, title: "Change " + n, reason: "changes governance code",
      tier: n === 2 ? "YELLOW" : "RED", required: n === 4 ? ["missing"] : ["tests"] };
  });
  const ts = Math.floor(Date.now() / 1000);
  const body = JSON.stringify({ items, ts, chat: env.TELEGRAM_CHAT_ID });
  const request = key => new Request("https://router.example/daily", {
    method: "POST", body, headers: { "x-agentops-digest": "sha256=" +
      createHmac("sha256", key).update("agentops-daily\n" + body).digest("hex") },
  });
  const orig = globalThis.fetch;
  globalThis.fetch = world.fetchImpl;
  try {
    assert.equal((await worker.fetch(request("wrong"), env)).status, 401);
    assert.equal(world.tg.length, 0);
    const res = await worker.fetch(request(env.TELEGRAM_BOT_TOKEN), env);
    assert.deepEqual((await res.json()).handled.sort(), [0, 1, 2, 3]);
    assert.equal(world.tg.length, 1);
    const msg = batchMessage(world);
    assert.equal(msg.text.split("\n").length, 6);
    assert.match(msg.text, /Batch approval · 2 PRs/);
    assert.match(msg.text, /app #2 🟡/);
    assert.doesNotMatch(msg.text, /app #[34]/);
    const first = await tap(env, world, findBtn(msg.reply_markup, /Approve all 2/).callback_data, { nowSec: ts + 1 });
    const confirm = findBtn(lastEdit(first.calls).reply_markup, /Confirm approve/).callback_data;
    world.prs.get("acme/app#2").ci = "red";
    await tap(env, world, confirm, { nowSec: ts + 2 });
    assert.deepEqual(world.writes.map(w => w.pr), [1]);
  } finally { globalThis.fetch = orig; }
});

test("a signed close updates both the original single card and the batch, invalidating the old version", async () => {
  const { world, env } = await setupTwo();
  await remember(env, cardFor("acme/app", 1, sha("a")), 55);
  const btn = findBtn(batchMessage(world).reply_markup, /Approve all 2/);
  const body = JSON.stringify({ action: "closed", repository: { full_name: "acme/app" },
    pull_request: { number: 1, state: "closed", merged: true, head: { sha: sha("a") } } });
  const req = new Request("https://router.example/", { method: "POST", body, headers: {
    "x-github-event": "pull_request", "x-hub-signature-256": "sha256=" + createHmac("sha256", "hook").update(body).digest("hex"),
  } });
  const orig = globalThis.fetch;
  globalThis.fetch = world.fetchImpl;
  try { await worker.fetch(req, { ...env, WEBHOOK_SECRET: "hook" }); }
  finally { globalThis.fetch = orig; }
  const edits = world.tg.filter(([m]) => m === "editMessageText").map(([, data]) => data);
  assert.deepEqual(edits.map(e => e.message_id), [55, 101]);
  for (const e of edits) assert.match(e.text, /✅ Merged, nothing to do/);
  assert.deepEqual(edits[0].reply_markup.inline_keyboard, []);
  assert.ok(findBtn(edits[1].reply_markup, /Approve all 1/));
  const stale = await tap(env, world, btn.callback_data);
  assert.match(lastAnswer(stale.calls).text, /batch changed/);
  assert.deepEqual(world.writes, []);
});

test("batch confirmation reports a merged PR in Chinese and keeps one line per PR", async () => {
  const { world, env } = await setupTwo({ extraEnv: { TELEGRAM_LOCALE: "zh" } });
  const approve = findBtn(batchMessage(world).reply_markup, /Approve all/);
  const step = await tap(env, world, approve.callback_data);
  const confirmation = lastEdit(step.calls);
  assert.equal(confirmation.text.split("\n").length, 5);
  const pr = world.prs.get("acme/app#1");
  pr.mergeOnRead = pr.reads + 1;
  const done = await tap(env, world, findBtn(confirmation.reply_markup, /确认批准/).callback_data);
  assert.match(lastEdit(done.calls).text, /app #1 已跳过：✅ 已合并，无需操作/);
  assert.deepEqual(world.writes.map(w => w.pr), [2]);
});
