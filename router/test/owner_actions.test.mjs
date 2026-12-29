import test from "node:test";
import assert from "node:assert/strict";
import { createHmac, generateKeyPairSync } from "node:crypto";
import worker, { ApprovalBatchStore, handleTelegramWebhook } from "../src/index.js";

const repo = "acme/service";
const head = "a".repeat(40);
const old = "a".repeat(39) + "b";
const base = "c".repeat(40);
const owner = { type: "User", login: "owner" };
const bot = { type: "Bot", login: "coord[bot]" };
const approval = { id: 33, event: "labeled", actor: owner, label: { name: "owner-approved" } };
const commit = sha => ({ event: "committed", sha });
const state = data => ({ user: bot, body: "<!-- agentops-state " + JSON.stringify(data) + " -->" });
const buttons = msg => msg.reply_markup.inline_keyboard.flat();
const RENEWED = [
  ["DELETE", "issues/7/labels/owner-approved", undefined], ["POST", "issues/7/labels", { labels: ["owner-approved"] }]];
const failure = context => ({ context, state: "failure", description: "R1: base-outdated" });

function namespace(env) {
  const data = new Map();
  const storage = {
    get: async key => structuredClone(data.get(key)),
    put: async (key, item) => data.set(key, structuredClone(item)),
    delete: async key => data.delete(key),
    list: async ({ prefix }) => new Map([...data].filter(([k]) => k.startsWith(prefix))),
  };
  const store = new ApprovalBatchStore({ storage }, env);
  return { idFromName: n => n, get: () => ({ fetch: (url, init) => store.fetch(new Request(url, init)) }) };
}

function github(env, event, payload) {
  const body = JSON.stringify({ repository: { full_name: repo }, ...payload });
  const sig = createHmac("sha256", env.WEBHOOK_SECRET).update(body).digest("hex");
  return worker.fetch(new Request("https://router.example/", {
    method: "POST", body, headers: { "x-github-event": event, "x-hub-signature-256": "sha256=" + sig },
  }), env);
}

function tap(w, msg, { user = 2, chat = 1, delay = 0, data = buttons(msg)[0].callback_data } = {}) {
  return handleTelegramWebhook(new Request("https://router.example/telegram", {
    method: "POST", headers: { "x-telegram-bot-api-secret-token": w.env.TELEGRAM_WEBHOOK_SECRET },
    body: JSON.stringify({ callback_query: {
      id: "cb", from: { id: user }, data, message: { ...msg, chat: { id: chat } },
    } }),
  }), w.env, fetch, Math.floor(Date.now() / 1000) + delay);
}

function reads(w, path) {
  if (path === "pulls/7") w.prReads = (w.prReads || 0) + 1;
  if (path === "pulls/7" && w.afterReviewStates?.length) w.pr.mergeable_state = w.afterReviewStates.shift();
  const routes = {
    "pulls/7": w.pr, "issues/7/comments": w.comments, "issues/7/timeline": w.timeline, "pulls/7/files": w.files,
    "pulls/8": { ...w.pr, number: 8 }, "issues/8/comments": w.comments,
    "branches/main": { name: "main", commit: { sha: base }, protection: { required_status_checks: { contexts: ["ci"] } } },
    "rules/branches/main": w.rules,
    ["commits/" + head + "/check-runs"]: { total_count: w.total, check_runs: [w.check] },
    ["commits/" + head + "/status"]: { statuses: w.statuses },
    ["commits/" + head + "/statuses"]: w.statuses, ["commits/" + head + "/pulls"]: [w.pr],
    ["compare/" + base + "..." + head]: { behind_by: w.behind ?? (w.pr.mergeable_state === "behind" ? 1 : 0) },
  };
  if (!Object.hasOwn(routes, path)) throw Error("Unexpected path");
  return Response.json(routes[path]);
}

async function writes(w, path, init) {
  w.writes.push([init.method, path, init.body && JSON.parse(init.body)]);
  if (path === "pulls/7/update-branch" && w.refusal) return Response.json(w.refusal, { status: w.code });
  if (path === "pulls/7/reviews") {
    if (w.refuseReview) return Response.json({ message: "Review rejected" }, { status: 422 });
    await w.afterReview();
    return Response.json({ state: "APPROVED", commit_id: head, user: owner }, { status: 201 });
  }
  if (path === "pulls/7/merge") {
    if (w.refusal) return Response.json(w.refusal, { status: w.code });
    return Response.json({ merged: true });
  }
  if (path === "issues/7/labels/owner-approved") w.pr.labels = [];
  return Response.json({}, { status: 202 });
}

function network(w) {
  return async (url, init) => {
    const { pathname, hostname } = new URL(url);
    if (hostname === "api.telegram.org") {
      const method = pathname.split("/").at(-1);
      const body = JSON.parse(init.body);
      if (method === "sendMessage") body.message_id = w.sendMessage.length + 40;
      w[method].push(body);
      if (method === "sendMessage" && w.sendResponse) return w.sendResponse();
      return Response.json({ ok: true, result: { message_id: body.message_id } });
    }
    if (init.headers.authorization !== "Bearer org-test") throw Error("Wrong PAT");
    const path = pathname.slice(("/repos/" + repo + "/").length);
    return init.method === "GET" ? reads(w, path) : writes(w, path, init);
  };
}

function fixture(t) {
  const env = {
    ALLOWED_OWNERS: "acme", OWNER_LOGIN: "owner", COORDINATOR_LOGIN: "coord", OWNER_APPROVAL_PAT_ACME: "org-test",
    TELEGRAM_CHAT_ID: "1", TELEGRAM_OWNER_USER_ID: "2", TELEGRAM_LOCALE: "zh",
    TELEGRAM_WEBHOOK_SECRET: "telegram", TELEGRAM_BOT_TOKEN: "bot", WEBHOOK_SECRET: "github",
  };
  env.APPROVAL_BATCH_STORE = namespace(env);
  const w = {
    env, sendMessage: [], editMessageText: [], answerCallbackQuery: [], writes: [], files: [], total: 1,
    timeline: [commit(head), approval], comments: [state({ _head: head, merge_refused_head: head, required_checks: ["ci"] })],
    status: () => github(env, "status", { sha: head, context: "risk-gate", state: "failure", description: "needs owner-approved" }),
    emit: () => github(env, "issue_comment", {
      action: "edited", issue: { number: 7, pull_request: {}, labels: w.pr.labels }, comment: w.comments[0],
    }),
    pr: {
      number: 7, title: "Change rules\nfor this project", user: { type: "Bot" }, state: "open",
      head: { sha: head }, base: { ref: "main", sha: base }, labels: [approval.label], mergeable_state: "blocked",
    },
    rules: [{ type: "pull_request", parameters: { require_extra_approval_for_unattributed_changes: true } }],
    check: { id: 12, name: "ci", status: "completed", conclusion: "success" }, statuses: [],
    afterReview: () => { w.pr.mergeable_state = "clean"; }, last: () => w.editMessageText.at(-1),
  };
  t.mock.method(globalThis, "fetch", network(w));
  return w;
}

function card(msg, title) {
  assert.equal(buttons(msg)[0].text, title);
  assert.ok(msg.text.split("\n").length <= 6);
  assert.ok(buttons(msg)[0].callback_data.length <= 64);
}

test("A: one signed update for an outdated base with an old approval, including concurrent callbacks", async t => {
  const w = fixture(t);
  w.timeline = [commit(old), approval, commit(head)];
  w.statuses = [failure("risk-gate"), failure("ai-review")];
  w.behind = 3;
  await Promise.all([w.emit(), w.emit(), w.status()]);
  assert.equal(w.sendMessage.length, 1);
  const msg = w.sendMessage[0];
  card(msg, "🔄 更新分支");
  assert.equal(msg.text, "🔄 service #7\nChange rules for this project\n\n原因：基线已更新\n下一步：同步分支后重新检查");
  assert.equal(buttons(msg)[1].url, "https://github.com/acme/service/pull/7/files");
  await tap(w, msg, { user: 3 });
  await tap(w, msg, { chat: 3 });
  await tap(w, msg, { data: buttons(msg)[0].callback_data.replace(":u:", ":A:") });
  await tap(w, { ...msg, message_id: 100 });
  assert.deepEqual(w.writes, []);
  await Promise.all([tap(w, msg), tap(w, msg)]);
  assert.deepEqual(w.writes, [["PUT", "pulls/7/update-branch", { expected_head_sha: head }]]);
  assert.match(w.last().text, /已请求更新/);
  assert.deepEqual(buttons(w.last()), []);
});

for (const [code, message, locale, result, link] of [
  [422, "user doesn't have permission to update head repository", "zh",
    "❌ 无权自动更新\n下一步：在 GitHub 点 Update branch", "在 GitHub 更新分支"],
  [403, "Forbidden", "en", "❌ Cannot update automatically\nNext step: Use Update branch on GitHub", "Update on GitHub"],
  [422, "Head changed", "zh", "❌ Head changed"],
]) {
  test("A: update refusal " + code + " " + message, async t => {
    const w = fixture(t);
    w.env.TELEGRAM_LOCALE = locale;
    w.pr.mergeable_state = "behind";
    w.statuses = [failure("risk-gate")];
    w.code = code;
    w.refusal = { message };
    await w.emit();
    await tap(w, w.sendMessage[0]);
    assert.deepEqual(w.writes, [["PUT", "pulls/7/update-branch", { expected_head_sha: head }]]);
    assert.equal(w.last().text.split("\n\n").at(-1), result);
    assert.equal(w.answerCallbackQuery.at(-1).text, result);
    assert.deepEqual(buttons(w.last()), link ? [{ text: link, url: `https://github.com/${repo}/pull/7` }] : []);
  });
}

test("A: no unrelated failures and recheck behind, hold, open and full head before updating", async t => {
  const w = fixture(t);
  w.pr.mergeable_state = "behind";
  w.statuses = [failure("ai-review")];
  w.check.conclusion = "failure";
  await w.emit();
  assert.equal(w.sendMessage.length, 0);
  w.check.conclusion = "success";
  await w.emit();
  w.pr.mergeable_state = "clean";
  await tap(w, w.sendMessage[0]);
  assert.deepEqual(w.writes, []);
  assert.match(w.last().text, /已停止/);
});

test("B: ruleset approval requires confirmation then pinned APPROVE and squash once", async t => {
  const w = fixture(t);
  await w.emit();
  const msg = w.sendMessage[0];
  card(msg, "✅ 审核并合并");
  await tap(w, msg);
  const confirm = w.last();
  card(confirm, "✅ 确认");
  assert.match(confirm.text, /5 分钟/);
  assert.deepEqual(w.writes, []);
  await Promise.all([tap(w, confirm), tap(w, confirm)]);
  assert.deepEqual(w.writes, [
    ["POST", "pulls/7/reviews", { event: "APPROVE", commit_id: head }],
    ["PUT", "pulls/7/merge", { sha: head, merge_method: "squash" }],
  ]);
  assert.match(w.last().text, /已审核并合并 · aaaaaaa$/);
  assert.deepEqual(buttons(w.last()), []);
});

test("B: new governance policy uses manual flow without an extra review rule, cancel and expiry revoke confirms", async t => {
  const w = fixture(t);
  w.env.TELEGRAM_LOCALE = "en";
  w.rules = [];
  w.pr.mergeable_state = "clean";
  await w.emit();
  assert.equal(w.sendMessage.length, 0);
  w.files = [{ filename: ".github/governance/policy.json", status: "added" }];
  await w.emit();
  card(w.sendMessage[0], "✅ Review & merge");
  await tap(w, w.sendMessage[0]);
  const first = w.last();
  await tap(w, first, { data: buttons(first)[1].callback_data });
  await tap(w, first);
  await tap(w, w.last());
  await tap(w, w.last(), { delay: 301 });
  assert.deepEqual(w.writes, []);
  card(w.last(), "✅ Review & merge");
});

const changes = {
  "full head": w => { w.pr.head.sha = old; },
  "base": w => { w.pr.base.sha = old; },
  "closed": w => { w.pr.state = "closed"; },
  "on hold": w => { w.pr.labels.push({ name: "do-not-merge/hold" }); },
  "approval gone": w => { w.pr.labels = []; },
  "approval on previous head": w => { w.timeline = [commit(old), approval, commit(head)]; },
  "wrong actor": w => { w.timeline[1] = { ...approval, actor: bot }; },
  "red CI": w => { w.check.conclusion = "failure"; },
  "failed gate": w => { w.statuses = [{ context: "risk-gate", state: "failure" }]; },
  "truncated results": w => { w.total = 2; },
  "missing required check": w => { w.rules.push({ type: "required_status_checks",
    parameters: { required_status_checks: [{ context: "lint" }] } }); },
};

for (const [name, change] of Object.entries(changes)) {
  test("B: stop before review on " + name, async t => {
    const w = fixture(t);
    await w.emit();
    await tap(w, w.sendMessage[0]);
    change(w);
    await tap(w, w.last());
    assert.deepEqual(w.writes, []);
    assert.match(w.last().text, /已停止/);
  });
}

test("B: CI changing between review and merge stops the merge", async t => {
  const w = fixture(t);
  w.afterReview = () => changes["red CI"](w);
  await w.emit();
  await tap(w, w.sendMessage[0]);
  await tap(w, w.last());
  assert.equal(w.writes.length, 1);
  assert.match(w.last().text, /⚠️ 已审核，未合并\n原因：合并受阻/);
});

async function confirmReview(w) {
  await w.emit();
  await tap(w, w.sendMessage.at(-1));
  const confirm = w.last();
  await tap(w, confirm);
  return confirm;
}

for (const state of ["clean", "unstable", "has_hooks"]) {
  test("B: permitted post-review state " + state + " only sends a pinned squash", async t => {
    const w = fixture(t);
    w.afterReview = () => { w.pr.mergeable_state = state; };
    await confirmReview(w);
    assert.deepEqual(w.writes.slice(1), [["PUT", "pulls/7/merge", { sha: head, merge_method: "squash" }]]);
  });
}

for (const state of ["behind", "dirty", "unknown", "unexpected", undefined]) {
  test("B: post-review state " + state + " stops before merge and explains why", async t => {
    const w = fixture(t);
    w.afterReview = () => { w.pr.mergeable_state = state; };
    await confirmReview(w);
    assert.deepEqual(w.writes.map(write => write[1]), ["pulls/7/reviews"]);
    assert.match(w.last().text, /已审核.*未合并/);
    const reasons = { behind: "分支落后", dirty: "存在冲突", unknown: "状态未知" };
    assert.ok(w.last().text.endsWith("原因：" + (reasons[state ?? "unknown"] || state)));
    assert.deepEqual(buttons(w.last()), []);
  });
}

test("B: GitHub can block the final PR read after a clean inspection", async t => {
  const w = fixture(t);
  w.env.TELEGRAM_LOCALE = "en";
  w.afterReview = () => { w.afterReviewStates = ["clean", "blocked"]; };
  await confirmReview(w);
  assert.equal(w.writes.length, 1);
  assert.match(w.last().text, /Reviewed\. Waiting for Autoland\nUsually done within two minutes$/);
});

test("B: pr-review-signal rerun stops merge and a clean PR gets one fresh two-step card", async t => {
  const w = fixture(t);
  w.afterReview = () => {
    w.pr.mergeable_state = "clean";
    w.statuses = [{ id: 41, context: "risk-gate", state: "pending" }];
  };
  const stale = await confirmReview(w);
  assert.match(w.last().text, /未合并/);
  await w.emit();
  assert.equal(w.sendMessage.length, 1);
  w.statuses = [{ id: 42, context: "risk-gate", state: "success" }];
  await Promise.all([w.emit(), w.emit()]);
  assert.equal(w.sendMessage.length, 2);
  card(w.sendMessage[1], "✅ 审核并合并");
  await tap(w, stale);
  await tap(w, w.sendMessage[1]);
  card(w.last(), "✅ 确认");
  assert.equal(w.writes.length, 1);
  w.afterReview = () => {};
  await tap(w, w.last());
  assert.equal(w.writes.at(-1)[1], "pulls/7/merge");
  await w.emit();
  assert.equal(w.sendMessage.length, 2);
});

test("B: stopped action releases the same head and fingerprint, without replaying the confirm", async t => {
  const w = fixture(t);
  await w.emit();
  await tap(w, w.sendMessage[0]);
  const confirm = w.last();
  w.pr.labels.push({ name: "changed" });
  await tap(w, confirm);
  assert.match(w.last().text, /已停止/);
  w.pr.labels.pop();
  await Promise.all([w.emit(), w.emit()]);
  assert.equal(w.sendMessage.length, 2);
  await tap(w, confirm);
  assert.deepEqual(w.writes, []);
});

test("B: a different green check fingerprint replaces the waiting card exactly once", async t => {
  const w = fixture(t);
  await w.emit();
  w.check.id++;
  await Promise.all([w.emit(), w.emit()]);
  assert.equal(w.sendMessage.length, 2);
  assert.equal(w.last().message_id, w.sendMessage[0].message_id);
  assert.match(w.last().text, /Change rules for this project\n\n🔄 状态已变，请查看最新卡片$/);
  assert.deepEqual(buttons(w.last()), []);
  await tap(w, w.sendMessage[0]);
  assert.equal(w.editMessageText.length, 1);
  await tap(w, w.sendMessage[1]);
  card(w.last(), "✅ 确认");
});

test("B: a green policy check rerun after review requires a fresh card on the same full head", async t => {
  const w = fixture(t);
  w.pr.mergeable_state = "clean";
  w.rules = [];
  w.files = [{ filename: "governance/policy.json", status: "added" }];
  w.afterReview = () => { w.check.id++; };
  const stale = await confirmReview(w);
  assert.match(w.last().text, /状态有变.*未合并/);
  await Promise.all([w.emit(), w.emit()]);
  assert.equal(w.sendMessage.length, 2);
  await tap(w, stale);
  assert.deepEqual(w.writes.map(write => write[1]), ["pulls/7/reviews"]);
});

test("B: an old action finishing late cannot release the replacement card", async t => {
  const w = fixture(t);
  w.afterReview = async () => {
    w.check.id++;
    await w.emit();
  };
  await confirmReview(w);
  assert.equal(w.sendMessage.length, 2);
  await w.emit();
  assert.equal(w.sendMessage.length, 2);
  await tap(w, w.sendMessage[1]);
  card(w.last(), "✅ 确认");
});

for (const code of [405, 200, 422]) {
  test("B: GitHub refusal is displayed verbatim, no fallback or replay " + code, async t => {
    const w = fixture(t);
    w.refuseReview = code === 422;
    w.refusal = { message: "Required reviews not met.", merged: false };
    w.code = code;
    await w.emit();
    await tap(w, w.sendMessage[0]);
    const confirm = w.last();
    await tap(w, confirm);
    await tap(w, confirm);
    assert.equal(w.writes.length, w.refuseReview ? 1 : 2);
    assert.ok(w.last().text.endsWith(w.refuseReview ? "Review rejected" : w.refusal.message));
    await Promise.all([w.emit(), w.emit()]);
    assert.equal(w.sendMessage.length, 2);
  });
}

function changed(w) {
  w.timeline = [commit(old), approval, commit(head)];
  w.comments = [state({ _head: head, ai_head: head, escalated_head: old, card_urgency: "daily_digest", tier: "RED" })];
  w.statuses = [{ context: "risk-gate", state: "failure", description: "R3: needs owner-approved" }];
}

test("C: edited state and CI redeliveries re-card a stale label once, renewal needs a new Owner event", async t => {
  const w = fixture(t);
  changed(w);
  w.check.status = "in_progress";
  await w.emit();
  assert.equal(w.sendMessage.length, 0);
  w.check.status = "completed";
  await Promise.all([w.emit(), w.status(), w.emit()]);
  assert.equal(w.sendMessage.length, 1);
  card(w.sendMessage[0], "✅ 重新批准");
  await tap(w, w.sendMessage[0]);
  assert.deepEqual(w.writes, []);
  w.pr.base.sha = "d".repeat(40); // Another merge between the card and the confirmation.
  await tap(w, w.last());
  assert.deepEqual(w.writes, RENEWED);
});

test("C: same-diff carry is not renewed, untrusted state events are ignored", async t => {
  const w = fixture(t);
  changed(w);
  w.comments = [state({ _head: head, owner_approval_carried: {
    result: "carried", old_head: old, new_head: head, patch_id: "d".repeat(64),
  } })];
  await w.emit();
  changed(w);
  w.comments[0].user = owner;
  await w.emit();
  assert.equal(w.sendMessage.length, 0);
});

test("C: no label, old escalation, new head gets one decision across state, status and decision events", async t => {
  const w = fixture(t);
  changed(w);
  w.pr.labels = [{ name: "needs-human" }];
  await Promise.all([w.emit(), w.status()]);
  const comment = { user: bot, body: [
    "@owner needs a human: changes governance code.",
    "- **Action / rollback**: Add `owner-approved` to approve.",
    '<!-- agentops-decision ' + JSON.stringify({ repo, pr: 7, head_sha: head, tier: "RED" }) + ' -->',
  ].join("\n") };
  await github(w.env, "issue_comment", { action: "created", issue: { number: 7, pull_request: {} }, comment });
  assert.equal(w.sendMessage.length, 1);
  assert.ok(buttons(w.sendMessage[0])[0].callback_data.startsWith("a2:a:"));
});

test("C: synchronize survives pending CI even when the state only records _head and ai_head", async t => {
  const w = fixture(t);
  changed(w);
  w.comments = [state({ _head: head, ai_head: head })];
  w.pr.labels = [{ name: "needs-human" }];
  w.check.status = "in_progress";
  await github(w.env, "pull_request", { action: "synchronize", before: old, pull_request: w.pr });
  assert.equal(w.sendMessage.length, 0);
  w.check.status = "completed";
  await w.status();
  await w.emit();
  assert.equal(w.sendMessage.length, 1);
  assert.ok(buttons(w.sendMessage[0])[0].callback_data.startsWith("a2:a:"));
});

function digest(w, stale, count = 1) {
  const items = Array.from({ length: count }, (_, i) =>
    ({ repo, number: 7 + i, head_sha: head, tier: "RED", title: "Update", required: ["ci"], stale }));
  const body = JSON.stringify({ ts: Math.floor(Date.now() / 1000), chat: w.env.TELEGRAM_CHAT_ID, items });
  const sig = createHmac("sha256", w.env.TELEGRAM_BOT_TOKEN).update("agentops-daily\n" + body).digest("hex");
  return worker.fetch(new Request("https://router.example/daily", {
    method: "POST", body, headers: { "x-agentops-digest": "sha256=" + sig },
  }), w.env);
}

for (const stale of [false, true]) {
  test("C: daily delivery and the state fallback share a head reservation, stale=" + stale, async t => {
    const w = fixture(t);
    changed(w);
    w.pr.labels = [{ name: "needs-human" }, ...(stale ? [approval.label] : [])];
    const [res] = await Promise.all([digest(w, stale), w.status(), w.emit()]);
    assert.deepEqual((await res.json()).handled, [0]);
    assert.equal(w.sendMessage.length, 1);
    assert.ok(buttons(w.sendMessage[0])[0].callback_data.startsWith(stale ? "p1:a:" : "a2:a:"));
    assert.deepEqual(w.writes, []);
  });
}

function deliveryFixture(t, route) {
  const w = fixture(t);
  if (route === "owner") return { w, deliver: w.emit };
  w.pr.labels = [{ name: "needs-human" }];
  if (route === "decision") {
    changed(w);
    return { w, deliver: w.emit };
  }
  const count = route === "batch" ? 2 : 1;
  const deliver = async () => (await (await digest(w, false, count)).json()).handled;
  return { w, deliver };
}

for (const route of ["owner", "decision", "single", "batch"]) {
  const daily = route === "single" || route === "batch";
  test(route + ": explicit rejection releases every reservation immediately", async t => {
    const { w, deliver } = deliveryFixture(t, route);
    w.sendResponse = () => Response.json({ ok: false }, { status: 400 });
    const failed = await deliver();
    if (daily) assert.deepEqual(failed, []);
    w.sendResponse = null;
    const sent = await deliver();
    if (daily) assert.deepEqual(sent, route === "batch" ? [0, 1] : [0]);
    await deliver();
    assert.equal(w.sendMessage.length, 2);
  });

  for (const failure of ["timeout", "missing message id"]) {
    test(route + ": retry at exactly ten minutes after " + failure, async t => {
      const { w, deliver } = deliveryFixture(t, route);
      let now = Date.now();
      t.mock.method(Date, "now", () => now);
      w.sendResponse = () => {
        if (failure === "timeout") throw Error("timeout");
        return Response.json({ ok: true, result: {} });
      };
      const failed = await deliver();
      if (daily) assert.deepEqual(failed, []);
      w.sendResponse = null;
      now += 599000;
      await deliver();
      assert.equal(w.sendMessage.length, 1);
      now += 1000;
      const sent = await deliver();
      if (daily) assert.deepEqual(sent, route === "batch" ? [0, 1] : [0]);
      now += 600000;
      await deliver();
      assert.equal(w.sendMessage.length, 2);
    });
  }
}

for (const key of ["full head", "closed", "on hold", "red CI", "approval gone"]) {
  test("A: update blocked on " + key, async t => {
    const w = fixture(t);
    w.pr.mergeable_state = "behind";
    w.statuses = [failure("risk-gate")];
    await w.emit();
    changes[key](w);
    await tap(w, w.sendMessage[0]);
    assert.deepEqual(w.writes, []);
    assert.match(w.last().text, /已停止/);
  });
}

test("a merge edits the existing Owner card in Chinese without sending a new card", async t => {
  const w = fixture(t);
  w.pr.mergeable_state = "behind";
  w.statuses = [failure("risk-gate")];
  await w.emit();
  Object.assign(w.pr, { state: "closed", merged: true });
  await github(w.env, "pull_request", { action: "closed", pull_request: w.pr });
  assert.equal(w.sendMessage.length, 1);
  assert.equal(w.last().message_id, w.sendMessage[0].message_id);
  assert.equal(w.last().text, "🔄 service #7\nChange rules for this project\n\n✅ 已合并，无需操作");
  assert.deepEqual(buttons(w.last()), []);
});

for (const store of [true, false]) {
  test("a late decision skips merged and closed PRs with one live read, store=" + store, async t => {
    const w = fixture(t);
    if (!store) delete w.env.APPROVAL_BATCH_STORE;
    const comment = { user: bot, body: [
      "@owner needs a human: changes governance code.",
      '<!-- agentops-decision ' + JSON.stringify({ repo, pr: 7, head_sha: head }) + ' -->',
    ].join("\n") };
    const emit = () => github(w.env, "issue_comment", {
      action: "created", issue: { number: 7, title: "Update", state: "open", pull_request: {} }, comment,
    });
    w.pr.merged = true;
    await emit();
    w.pr.merged = false;
    w.pr.state = "closed";
    await emit();
    assert.equal(w.prReads, 2);
    assert.equal(w.sendMessage.length, 0);
    w.pr.state = "open";
    w.pr.labels = [];
    await emit();
    assert.equal(w.sendMessage.length, 1);
    assert.equal(w.prReads, 3);
    assert.deepEqual(w.writes, []);
  });
}

const coordKey = generateKeyPairSync("rsa", { modulusLength: 2048 }).privateKey.export({ format: "pem", type: "pkcs8" });

test("C: least-privilege PAT 403 on check/branch reads falls back once to read-only Coordinator token, writes stay on PAT", async t => {
  const w = fixture(t);
  w.env.COORDINATOR_APP_ID = "7";
  w.env.COORDINATOR_PRIVATE_KEY = coordKey;
  w.timeline = [commit(old), approval, commit(head)];
  w.comments = [state({ _head: head, escalated_head: head, escalated_can_approve: true, required_checks: ["ci"], tier: "RED" })];
  w.pr.labels = [{ name: "needs-human" }, approval.label];
  const tokenRequests = [];
  const writeAuth = [];
  const restricted = path => /^(?:commits\/.*\/(?:check-runs|status|statuses)|rules\/branches\/|branches\/)/.test(path);
  t.mock.method(globalThis, "fetch", async (url, init = {}) => {
    const { pathname, hostname } = new URL(url);
    if (hostname === "api.telegram.org") {
      const method = pathname.split("/").at(-1);
      const body = JSON.parse(init.body);
      if (method === "sendMessage") body.message_id = w.sendMessage.length + 40;
      w[method].push(body);
      return Response.json({ ok: true, result: { message_id: body.message_id } });
    }
    if (pathname === "/repos/" + repo + "/installation") return Response.json({ id: 55 });
    if (pathname === "/app/installations/55/access_tokens") {
      const body = JSON.parse(init.body);
      tokenRequests.push(body);
      return Response.json({ token: "coord-read-only" });
    }
    const path = pathname.slice(("/repos/" + repo + "/").length);
    if (init.method !== "GET") {
      writeAuth.push([init.method, path, init.headers.authorization]);
      return writes(w, path, init);
    }
    if (init.headers.authorization === "Bearer org-test" && restricted(path)) {
      return Response.json({ message: "Resource not accessible by personal access token" }, { status: 403 });
    }
    if (!["Bearer org-test", "Bearer coord-read-only"].includes(init.headers.authorization)) {
      throw Error("Unexpected authorization: " + init.headers.authorization);
    }
    return reads(w, path);
  });

  await w.emit();
  assert.equal(w.sendMessage.length, 1);
  card(w.sendMessage[0], "✅ 重新批准");
  assert.equal(tokenRequests.length, 1);
  assert.deepEqual(tokenRequests[0], {
    repositories: ["service"],
    permissions: { checks: "read", contents: "read", issues: "read", pull_requests: "read", statuses: "read" },
  });

  // Confirming renewal re-verifies with read fallback and executes label writes strictly with Owner PAT.
  await tap(w, w.sendMessage[0]);
  await tap(w, w.last());
  assert.deepEqual(writeAuth, [
    ["DELETE", "issues/7/labels/owner-approved", "Bearer org-test"],
    ["POST", "issues/7/labels", "Bearer org-test"],
  ]);
  assert.equal(tokenRequests.length, 2);

  // Daily stale renewal also survives least-privilege PAT 403 inside validateReadyPr.
  w.pr.labels = [{ name: "needs-human" }, approval.label];
  const res = await digest(w, true);
  assert.deepEqual((await res.json()).handled, [0]);
});

test("C: force-push after Owner approval sends renew card on fresh escalation, never allows update or merge", async t => {
  const w = fixture(t);
  w.timeline = [commit(old), approval, { event: "head_ref_force_pushed" }, commit(head)];
  w.comments = [state({ _head: head, escalated_head: head, escalated_can_approve: true, required_checks: ["ci"], tier: "RED" })];
  w.pr.labels = [{ name: "needs-human" }, approval.label];
  w.pr.mergeable_state = "behind";
  w.statuses = [failure("risk-gate")];
  // Must NOT offer automatic branch update when force-push invalidated approval.
  await w.emit();
  assert.equal(w.sendMessage.length, 0);

  // Once checks are clean (or only approval gate fails without base-outdated), deliver two-step renew card.
  w.pr.mergeable_state = "blocked";
  w.statuses = [{ context: "clearing-label", state: "success", creator: { login: "github-actions[bot]" },
    description: "owner-approved for PR 7 on this head at event 33 ok" }];
  await w.emit();
  assert.equal(w.sendMessage.length, 1);
  card(w.sendMessage[0], "✅ 重新批准");
  await tap(w, w.sendMessage[0]);
  await tap(w, w.last());
  assert.deepEqual(w.writes, RENEWED);
});

test("C: force-push after non-Owner label still fails closed with no renew card", async t => {
  const w = fixture(t);
  w.timeline = [commit(old), { ...approval, actor: bot }, { event: "head_ref_force_pushed" }, commit(head)];
  w.comments = [state({ _head: head, escalated_head: head, escalated_can_approve: true, required_checks: ["ci"], tier: "RED" })];
  w.pr.labels = [{ name: "needs-human" }, approval.label];
  await w.emit();
  assert.equal(w.sendMessage.length, 0);
});

test("B: post-review blocked state shows explicit waiting copy for active advisory AI window and pending CI", async t => {
  const futureDeadline = new Date(Date.now() + 20 * 60_000).toISOString().replace(/\.\d{3}Z$/, "Z");
  const w = fixture(t);
  w.comments = [{
    user: bot,
    body: `<!-- agentops-state ${JSON.stringify({ _head: head, merge_refused_head: head, ai_head: head, ai_wait_noted: head, required_checks: ["ci"] })} -->\n` +
      `**Autoland:** waiting: advisory AI review window (30m max; until ${futureDeadline})`,
  }];
  w.afterReview = () => { w.pr.mergeable_state = "blocked"; };
  await confirmReview(w);
  assert.equal(w.writes.length, 1);
  assert.match(w.last().text, /⏳ 已审核，等待自动合并\n原因：等待 Codex 建议性回执/);

  const wEn = fixture(t);
  wEn.env.TELEGRAM_LOCALE = "en";
  wEn.comments = [{
    user: bot,
    body: `<!-- agentops-state ${JSON.stringify({ _head: head, merge_refused_head: head, ci_waiting_head: head, required_checks: ["ci"] })} -->\n` +
      `**Autoland:** waiting for checks (1 pending: ci)`,
  }];
  wEn.afterReview = () => { wEn.pr.mergeable_state = "blocked"; };
  await confirmReview(wEn);
  assert.match(wEn.last().text, /⏳ Reviewed\. Waiting for Autoland\nReason: Waiting for required checks/);

  // Timed-out CI wait falls back to generic blocked copy.
  const wTimedOut = fixture(t);
  wTimedOut.comments = [{
    user: bot,
    body: `<!-- agentops-state ${JSON.stringify({ _head: head, merge_refused_head: head, ci_waiting_head: head, ci_waiting_timed_out: true, required_checks: ["ci"] })} -->\n` +
      `**Autoland:** waiting on CI (>2h; deferred to daily digest)`,
  }];
  wTimedOut.afterReview = () => { wTimedOut.pr.mergeable_state = "blocked"; };
  await confirmReview(wTimedOut);
  assert.match(wTimedOut.last().text, /⚠️ 已审核，未合并\n原因：合并受阻/);

  // An expired advisory window no longer holds Autoland back.
  const pastDeadline = new Date(Date.now() - 5 * 60_000).toISOString().replace(/\.\d{3}Z$/, "Z");
  const wExpired = fixture(t);
  wExpired.comments = [{
    user: bot,
    body: `<!-- agentops-state ${JSON.stringify({ _head: head, merge_refused_head: head, ai_head: head, ai_wait_noted: head, required_checks: ["ci"] })} -->\n` +
      `**Autoland:** waiting: advisory AI review window (30m max; until ${pastDeadline})`,
  }];
  wExpired.afterReview = () => { wExpired.pr.mergeable_state = "blocked"; };
  await confirmReview(wExpired);
  assert.match(wExpired.last().text, /⏳ 已审核，等待自动合并\n通常一两分钟内完成/);
});
