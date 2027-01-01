import test from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { setImmediate as tick } from "node:timers/promises";
import worker, { ApprovalBatchStore, buildDeployApprovalCardPayload } from "../src/index.js";

const repo = "acme/console";
const runId = 12345678901;
const sha = "abcdef0" + "a".repeat(33);
const url = `https://github.com/${repo}/actions/runs/${runId}`;
const environment = (id, name) => ({
  environment: { id, name }, reviewers: [{ type: "User", reviewer: { login: "owner" } }],
});

// Exercise the actual DO fetch wrapper. Eviction drops the queue but keeps persisted records.
function namespace(env) {
  const objects = new Map();
  const disks = new Map();
  function get(name) {
    if (!disks.has(name)) disks.set(name, new Map());
    const data = disks.get(name);
    const storage = {
      async get(k) { await tick(); return structuredClone(data.get(k)); },
      async put(k, v) { await tick(); data.set(k, structuredClone(v)); },
      async delete(k) { await tick(); data.delete(k); },
      async list({ prefix }) { await tick(); return structuredClone(new Map([...data].filter(([k]) => k.startsWith(prefix)))); },
    };
    if (!objects.has(name)) objects.set(name, new ApprovalBatchStore({ storage }, env));
    return { fetch: (url, init) => objects.get(name).fetch(new Request(url, init)) };
  }
  return { get, idFromName: n => n, evict: () => objects.clear() };
}

function github(env, event, payload) {
  const body = JSON.stringify({ repository: { full_name: repo }, ...payload });
  const signature = createHmac("sha256", env.WEBHOOK_SECRET).update(body).digest("hex");
  return worker.fetch(new Request("https://router.example/", {
    method: "POST", body, headers: { "x-github-event": event, "x-hub-signature-256": "sha256=" + signature },
  }), env);
}

function click(env, message, button = 0, user = 2) {
  const data = message.reply_markup.inline_keyboard[0][button].callback_data;
  return worker.fetch(new Request("https://router.example/telegram", {
    method: "POST", headers: { "x-telegram-bot-api-secret-token": env.TELEGRAM_WEBHOOK_SECRET },
    body: JSON.stringify({ callback_query: {
      id: "callback", from: { id: user }, data, message: { ...message, chat: { id: 1 } },
    } }),
  }), env);
}

function fakeNetwork(world) {
  return async (url, init) => {
    await tick();
    if (url.startsWith("https://api.telegram.org/")) {
      const method = url.split("/").pop();
      const body = JSON.parse(init.body);
      if (method === "sendMessage") body.message_id = ++world.seq;
      world[method].push(body);
      if (world.lostResponse === method) throw new Error("no delivery acknowledgement");
      if (world.fail === method) return Response.json({ ok: false }, { status: 429 });
      return Response.json({ ok: true, result: { message_id: body.message_id } });
    }
    if (url.endsWith("/pending_deployments")) {
      if (init.method === "POST") world.reviews.push(JSON.parse(init.body));
      return Response.json(world.pending);
    }
    if (/\/actions\/runs\/\d+$/.test(url)) return Response.json(world.run);
    if (url.endsWith("/pulls")) return Response.json(world.prs);
    if (url.endsWith("/jobs?per_page=100")) return Response.json({ jobs: world.jobs });
    throw new Error("unexpected request");
  };
}

function fixture(t, overrides = {}) {
  const env = {
    ALLOWED_OWNERS: "acme", OWNER_LOGIN: "owner", OWNER_APPROVAL_PAT_ACME: "mock",
    TELEGRAM_CHAT_ID: "1", TELEGRAM_OWNER_USER_ID: "2", TELEGRAM_LOCALE: "zh",
    TELEGRAM_WEBHOOK_SECRET: "telegram", TELEGRAM_BOT_TOKEN: "bot", WEBHOOK_SECRET: "github",
    ...overrides,
  };
  env.APPROVAL_BATCH_STORE = namespace(env);
  const world = {
    env, seq: 70, reviews: [], sendMessage: [], editMessageText: [], deleteMessage: [], answerCallbackQuery: [],
    run: { id: runId, status: "waiting", head_sha: sha, run_attempt: 1 },
    pending: [environment(8, "runtime-strategy-switch-deploy-approval")],
    prs: [4, 2, 3, 1].map(number => ({ number, title: "omit this title", merged_at: "today" })),
    jobs: [],
    wait: (id = runId, name = repo) => github(env, "workflow_job", {
      repository: { full_name: name }, action: "waiting", workflow_job: { run_id: id },
    }),
    job: (name, conclusion = "failure") => github(env, "workflow_job", {
      action: "completed", workflow_job: { run_id: runId, conclusion, name, run_attempt: 1 },
    }),
    done: (conclusion, attempt = 1) => github(env, "workflow_run", {
      action: "completed", workflow_run: { id: runId, conclusion, run_attempt: attempt },
    }),
    tap: (...args) => click(env, ...args),
    last: () => world.editMessageText.at(-1),
  };
  t.mock.method(globalThis, "fetch", fakeNetwork(world));
  return world;
}

function checkCard(card, title) {
  assert.equal(card.message_id, 71);
  assert.equal(card.chat_id, "1");
  assert.equal(card.text.split("\n")[0], title + " · console");
  assert.equal(card.text.split("\n")[2], "");
  assert.ok(card.text.split("\n").filter(line => line.startsWith("· ")).length <= 8);
  assert.equal(card.text.includes(" · abcdef0"), /确认批准|已批准/.test(title));
  const [entity] = card.entities;
  assert.equal(entity.type, "text_link");
  assert.equal(entity.url, url);
  assert.equal(card.text.slice(entity.offset, entity.offset + entity.length), "运行链接");
}

test("concurrent waiting deliveries and retries after eviction edit a single durable message", async t => {
  const w = fixture(t);
  const responses = await Promise.all(Array.from({ length: 4 }, () => w.wait()));
  assert.ok(responses.every(r => r.status === 202));
  assert.equal(w.sendMessage.length, 1);
  const [card] = w.sendMessage;
  checkCard(card, "🚀 部署待批");
  assert.equal(card.text, "🚀 部署待批 · console\n控制台部署\n\n关联：4 个 PR\n· console #4\n· console #3\n· console #2\n· console #1\n运行链接");
  assert.deepEqual(card.reply_markup.inline_keyboard[0].map(b => b.text), ["✅ 批准", "❌ 拒绝"]);
  w.env.APPROVAL_BATCH_STORE.evict();
  w.prs.push({ number: 5, merged_at: "today" });
  await w.wait();
  assert.equal(w.sendMessage.length, 1);
  assert.match(w.last().text, /关联：5 个 PR\n· console #5/);
  for (const edit of w.editMessageText) checkCard(edit, "🚀 部署待批");
});

test("all owner environments get independent cards scoped by repo and run", async t => {
  const w = fixture(t, { TELEGRAM_LOCALE: "en" });
  w.pending.push(environment(9, "preview"));
  await Promise.all([w.wait(), w.wait()]);
  assert.equal(w.sendMessage.length, 2);
  assert.match(w.sendMessage[0].text, /Console deploy\n\nLinked PRs:/);
  assert.match(w.sendMessage[1].text, /preview\n\nLinked PRs:/);
  await w.wait(runId + 1);
  await w.wait(runId, "acme/other");
  await w.wait(runId, "other/console");
  assert.equal(w.sendMessage.length, 6);
  await w.tap(w.sendMessage[1], 1);
  await w.tap(w.last());
  assert.deepEqual(w.reviews[0].environment_ids, [9]);
  assert.match(w.last().text, /Deployment rejected/);
  const before = w.editMessageText.length;
  await w.done("failure");
  assert.equal(w.editMessageText.length, before + 1);
  assert.equal(w.last().message_id, 71);
  assert.match(w.last().text, /Deployment failed/);
});

test("one approval survives racing confirms, waiting retries and stale buttons, then success", async t => {
  const w = fixture(t);
  await w.wait();
  const [card] = w.sendMessage;
  assert.equal((await w.tap(card, 0, 99)).status, 403);
  assert.equal(w.editMessageText.length, 0);
  await w.tap(card);
  const confirm = w.last();
  checkCard(confirm, "⚠️ 确认批准部署？");
  await w.wait();
  assert.equal(w.editMessageText.length, 1);
  assert.equal(w.reviews.length, 0);
  await Promise.all([w.tap(confirm), w.tap(confirm)]);
  assert.equal(w.reviews.length, 1);
  assert.deepEqual(w.reviews[0].environment_ids, [8]);
  assert.equal(w.reviews[0].state, "approved");
  checkCard(w.last(), "✅ 已批准，部署中");
  assert.deepEqual(w.last().reply_markup.inline_keyboard, []);
  await w.wait();
  await w.job("preflight", "success");
  assert.equal(w.editMessageText.length, 2);
  w.env.APPROVAL_BATCH_STORE.evict();
  await Promise.all([w.done("success"), w.done("success")]);
  await w.tap(card);
  await w.tap(confirm);
  await w.wait();
  assert.equal(w.reviews.length, 1);
  assert.equal(w.sendMessage.length, 1);
  assert.equal(w.editMessageText.length, 3);
  checkCard(w.last(), "✅ 部署成功");
  assert.deepEqual(w.last().reply_markup.inline_keyboard, []);
  assert.equal(w.answerCallbackQuery.at(-1).show_alert, false);
});

test("cancel invalidates the confirmation and an externally reviewed tap clears stale buttons", async t => {
  const w = fixture(t);
  await w.wait();
  await w.tap(w.sendMessage[0]);
  const confirm = w.last();
  await w.tap(confirm, 1);
  checkCard(w.last(), "🚀 部署待批");
  await w.tap(confirm);
  w.pending = [];
  await w.tap(w.last(), 1);
  assert.equal(w.answerCallbackQuery.at(-1).show_alert, false);
  assert.equal(w.editMessageText.length, 3);
  checkCard(w.last(), "✅ 已处理，无需操作");
  assert.deepEqual(w.last().reply_markup.inline_keyboard, []);
  assert.equal(w.reviews.length, 0);
});

test("workflow_job in_progress automatically clears buttons when approved externally", async t => {
  const w = fixture(t);
  await w.wait();
  assert.equal(w.sendMessage[0].reply_markup.inline_keyboard[0].length, 2);
  w.pending = [];
  await github(w.env, "workflow_job", {
    action: "in_progress", workflow_job: { run_id: runId, run_attempt: 1 },
  });
  assert.equal(w.editMessageText.length, 1);
  checkCard(w.last(), "✅ 已处理，无需操作");
  assert.deepEqual(w.last().reply_markup.inline_keyboard, []);
  await w.done("success");
  checkCard(w.last(), "✅ 部署成功");
});

test("failed job names are retained until the run finishes", async t => {
  const w = fixture(t);
  await w.wait();
  await w.tap(w.sendMessage[0]);
  await w.tap(w.last());
  await w.job("publish");
  checkCard(w.last(), "✅ 已批准，部署中");
  await w.done("failure");
  checkCard(w.last(), "❌ 部署失败");
  assert.match(w.last().text, /失败步骤：publish/);
  await w.job("publish");
  assert.equal(w.editMessageText.length, 3);
  assert.deepEqual(w.last().reply_markup.inline_keyboard, []);
});

test("late failure job improves an incomplete result and retrying a run reuses its message", async t => {
  const w = fixture(t);
  await w.wait();
  await w.done("failure");
  await w.job("publish");
  checkCard(w.last(), "❌ 部署失败");
  assert.match(w.last().text, /失败步骤：publish/);
  w.run.run_attempt = 2;
  await w.wait();
  await w.done("failure", 1);
  checkCard(w.last(), "🚀 部署待批");
  w.jobs = [{ name: "build", conclusion: "success" }, { name: "release", conclusion: "failure" }];
  await w.done("failure", 2);
  checkCard(w.last(), "❌ 部署失败");
  assert.match(w.last().text, /失败步骤：release/);
  assert.equal(w.sendMessage.length, 1);
});

test("Telegram rejection permits retry, failed edit retries keep the original message ID", async t => {
  const w = fixture(t);
  w.fail = "sendMessage";
  assert.equal((await w.wait()).status, 502);
  w.fail = "";
  await w.wait();
  w.fail = "editMessageText";
  assert.equal((await w.done("success")).status, 502);
  w.fail = "";
  await w.done("success");
  assert.equal(w.sendMessage.length, 2);
  assert.equal(w.last().message_id, 72);
  assert.match(w.last().text, /部署成功/);
});

test("an ambiguous send does not produce a second message on retry", async t => {
  const w = fixture(t);
  w.lostResponse = "sendMessage";
  assert.equal((await w.wait()).status, 502);
  w.env.APPROVAL_BATCH_STORE.evict();
  w.lostResponse = "";
  assert.equal((await w.wait()).status, 502);
  assert.equal(w.sendMessage.length, 1);
});

test("a send without an answer counts as lost after ten minutes", async t => {
  const w = fixture(t);
  w.lostResponse = "sendMessage";
  assert.equal((await w.wait()).status, 502);
  w.lostResponse = "";
  const later = Date.now() + 601_000;
  t.mock.method(Date, "now", () => later);
  assert.equal((await w.wait()).status, 202);
  assert.equal(w.sendMessage.length, 2);
  await w.wait();
  assert.equal(w.sendMessage.length, 2);
});

test("a card that waited for six hours moves to the end of the chat once and stays usable", async t => {
  const w = fixture(t);
  await w.wait();
  let now = Date.now();
  t.mock.method(Date, "now", () => now);
  now += 5 * 3_600_000;
  await w.wait();
  assert.equal(w.sendMessage.length, 1);
  now += 2 * 3_600_000;
  await w.wait();
  assert.deepEqual([w.sendMessage.length, w.deleteMessage.map(m => m.message_id)], [2, [71]]);
  now += 8 * 3_600_000;
  await w.wait();
  assert.equal(w.sendMessage.length, 2);
  await w.tap(w.sendMessage[1]);
  assert.equal(w.last().message_id, 72);
  assert.match(w.last().text, /确认/);
});

test("noninteractive cards keep the run link through completion and never have approval buttons", async t => {
  const w = fixture(t, { TELEGRAM_OWNER_USER_ID: "" });
  await w.wait();
  checkCard(w.sendMessage[0], "🚀 部署待批");
  assert.deepEqual(w.sendMessage[0].reply_markup.inline_keyboard, []);
  await w.done("success");
  checkCard(w.last(), "✅ 部署成功");
});

test("compact English and unknown environments use a bounded PR summary with no extra lines", () => {
  const info = {
    repo, runId, envId: 1, envName: "staging\npreview", headSha: sha,
    mergedPrs: Array.from({ length: 10 }, (_, i) => ({ number: i + 1, title: "verbose title" })),
  };
  const card = buildDeployApprovalCardPayload(info, "en");
  assert.deepEqual(card.text.split("\n"), [
    "🚀 Deploy approval · console", "staging preview", "", "Linked PRs: 10",
    ...Array.from({ length: 8 }, (_, i) => "· console #" + (i + 1)), "+2 more", "View run",
  ]);
  assert.equal(card.entities[0].url, url);
});

test("a late confirmation reviews nothing and restores a card that still works", async t => {
  t.mock.timers.enable({ apis: ["Date"], now: 1_800_000_000_000 });
  const w = fixture(t);
  await w.wait();
  const [card] = w.sendMessage;
  for (const button of [0, 1]) {
    await w.tap(card, button);
    const confirm = w.last();
    t.mock.timers.setTime(Date.now() + 301_000);
    await w.tap(confirm, 0);
    assert.equal(w.reviews.length, 0);
    checkCard(w.last(), "🚀 部署待批");
    assert.match(w.answerCallbackQuery.at(-1).text, /确认已超时，未执行任何操作/);
    Object.assign(card, w.last());
  }
  await w.tap(card, 0);
  await w.tap(w.last(), 0);
  assert.equal(w.reviews.length, 1);
  assert.equal(w.reviews[0].state, "approved");
});

test("a late confirmation on a finished, changed or replaced deployment keeps the real reason", async t => {
  for (const change of [
    w => { w.run.status = "completed"; w.run.conclusion = "cancelled"; w.pending = []; },
    w => { w.pending = []; },
    w => { w.run.head_sha = "b".repeat(40); },
    (w, confirm) => { confirm.message_id += 1; },
  ]) {
    t.mock.timers.reset();
    t.mock.timers.enable({ apis: ["Date"], now: 1_800_000_000_000 });
    t.mock.restoreAll();
    const w = fixture(t);
    await w.wait();
    await w.tap(w.sendMessage[0], 0);
    const confirm = { ...w.last() };
    change(w, confirm);
    t.mock.timers.setTime(Date.now() + 301_000);
    await w.tap(confirm, 0);
    assert.equal(w.reviews.length, 0);
    assert.ok(w.answerCallbackQuery.at(-1).text);
    assert.doesNotMatch(w.answerCallbackQuery.at(-1).text, /卡片已恢复/, String(change));
  }
});
