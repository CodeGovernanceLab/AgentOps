import test from "node:test";
import assert from "node:assert/strict";
import { ApprovalBatchStore, buildDecisionCardPayload } from "../src/index.js";
import { maybeBatchCard, updatePrCards } from "../src/batch.js";
import { deliverCollected } from "../src/collect.js";

const MINUTE = 60_000;
const START = Date.now();
const head = (pr) => String(pr).padStart(2, "0").repeat(20);

function setup({ minutes = "15" } = {}) {
  const data = new Map();
  const world = { sent: [], edits: [], alarm: null, down: false, prs: new Map(), data };
  const storage = {
    get: async (k) => structuredClone(data.get(k)),
    put: async (k, v) => { data.set(k, structuredClone(v)); },
    delete: async (k) => data.delete(k),
    list: async ({ prefix = "" } = {}) => new Map([...data].filter(([k]) => k.startsWith(prefix))),
    setAlarm: async (t) => { world.alarm = t; },
    getAlarm: async () => world.alarm,
  };
  const env = {
    ALLOWED_OWNERS: "acme", COORDINATOR_LOGIN: "cgl-agent-coordinator", TELEGRAM_BOT_TOKEN: "bot-token",
    TELEGRAM_CHAT_ID: "1001", TELEGRAM_WEBHOOK_SECRET: "hook-secret", TELEGRAM_OWNER_USER_ID: "42",
    TELEGRAM_LOCALE: "en", OWNER_APPROVAL_PAT_ACME: "acme-pat", CARD_COLLECT_MINUTES: minutes,
  };
  const store = new ApprovalBatchStore({ storage }, env);
  env.APPROVAL_BATCH_STORE = store.local();
  world.fetchImpl = async (url, init = {}) => {
    const u = String(url);
    if (u.startsWith("https://api.telegram.org/")) {
      if (world.down) return Response.json({ ok: false }, { status: 502 });
      const method = u.split("/").pop(), body = JSON.parse(init.body);
      const list = method === "sendMessage" ? world.sent : world.edits;
      list.push(body);
      return Response.json({ ok: true, result: { message_id: 500 + world.sent.length } });
    }
    const pull = u.match(/\/pulls\/(\d+)$/);
    if (pull) {
      const pr = Number(pull[1]);
      return Response.json({ state: "open", head: { sha: head(pr) }, labels: [], ...world.prs.get(pr) });
    }
    if (u.includes("/comments")) return Response.json([]);
    if (u.includes("/check-runs")) {
      return Response.json({ total_count: 1, check_runs: [{ id: 1, name: "tests", status: "completed", conclusion: "success" }] });
    }
    return Response.json({ total_count: 0, statuses: [] });
  };
  const arrive = (pr, minute) => maybeBatchCard(env, cardFor(pr),
    { fetchImpl: world.fetchImpl, locale: "en", nowSec: Math.floor((START + minute * MINUTE) / 1000) });
  const tick = (minute) => {
    world.alarm = null; // the platform clears an alarm when it goes off
    return deliverCollected(env, world.fetchImpl, START + minute * MINUTE);
  };
  return { env, world, store, arrive, tick };
}

function cardFor(pr) {
  const meta = { ci_passed: true, deploy: false, head_sha: head(pr), pr, repo: "acme/app", tier: "RED", urgency: "immediate" };
  return buildDecisionCardPayload({
    action: "created", repository: { full_name: "acme/app", default_branch: "main" },
    issue: { number: pr, title: `Change ${pr}`, state: "open", labels: [], pull_request: {}, html_url: `https://github.com/acme/app/pull/${pr}` },
    comment: { user: { login: "cgl-agent-coordinator[bot]", type: "Bot" }, body: [
      "@boss needs a human: rule.", "", "**Owner Decision Card**", "- **Notification tier**: RED",
      "- **CI checks**: 4 passed, 0 failed", "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges.", "",
      `<!-- agentops-decision ${JSON.stringify(meta)} -->`].join("\n") },
  }, "cgl-agent-coordinator", "en", true);
}

test("pull requests of one matter that arrive within the wait give one card", async () => {
  const { world, arrive, tick } = setup();
  for (const [pr, minute] of [[1, 0], [2, 9], [3, 14]]) assert.equal((await arrive(pr, minute)).held, true);
  assert.ok(Math.abs(world.alarm - (START + 15 * MINUTE)) < 1000, "later cards do not extend the wait");
  await tick(14);
  assert.equal(world.sent.length, 0);
  await tick(15);
  assert.equal(world.sent.length, 1);
  assert.match(world.sent[0].text, /Batch approval · 3 PRs[^]*#1 [^]*#2 [^]*#3 /);
  await tick(30);
  assert.equal(world.sent.length, 1, "nothing is sent twice");
});

test("a card that stays alone is an ordinary single card, and the next one joins it at once", async () => {
  const { world, arrive, tick } = setup();
  await arrive(1, 0);
  await tick(15);
  assert.equal(world.sent.length, 1);
  assert.match(world.sent[0].text, /^🔴 RED · app #1/);
  assert.match(world.sent[0].reply_markup.inline_keyboard[0][0].callback_data, /^a2:a:/);
  const second = await arrive(2, 16);
  assert.equal(second.held, undefined);
  assert.match(world.sent[1].text, /Batch approval · 2 PRs/);
});

test("what needs no decision any more is dropped at the end of the wait", async () => {
  const { env, world, arrive, tick } = setup();
  for (const pr of [1, 2, 3, 4, 5]) await arrive(pr, 0);
  world.prs.set(1, { state: "closed" });
  world.prs.set(2, { head: { sha: head(99) } });
  world.prs.set(3, { labels: [{ name: "do-not-merge/hold" }] });
  await updatePrCards(env, { key: "acme/app#4", head: head(4), action: "labeled", label: "owner-approved", status: "ok" }, "en", world.fetchImpl);
  await tick(15);
  assert.equal(world.sent.length, 1);
  assert.match(world.sent[0].text, /app #5/);
  assert.ok(![...world.data.keys()].includes("collect"));
});

test("cards are kept and sent later when Telegram does not answer", async () => {
  for (const count of [1, 2]) {
    const { world, arrive, tick } = setup();
    for (let pr = 1; pr <= count; pr++) await arrive(pr, 0);
    world.down = true;
    await tick(15);
    assert.equal(world.sent.length, 0);
    assert.ok(Math.abs(world.alarm - (START + 16 * MINUTE)) < 1000);
    world.down = false;
    await tick(16);
    assert.equal(world.sent.length, 1);
    assert.match(world.sent[0].text, count === 1 ? /app #1/ : /Batch approval · 2 PRs/);
  }
});

test("more than eight give full batches and no pull request appears twice", async () => {
  const { world, arrive, tick } = setup();
  for (let pr = 1; pr <= 17; pr++) await arrive(pr, 0);
  await tick(15);
  const shown = world.sent.flatMap((m) => [...m.text.matchAll(/app #(\d+)/g)].map((x) => Number(x[1])));
  assert.equal(world.sent.length, 3);
  assert.deepEqual(shown.sort((a, b) => a - b), Array.from({ length: 17 }, (_, i) => i + 1));
});

test("without the setting a card is sent at once", async () => {
  const { world, arrive } = setup({ minutes: "0" });
  assert.equal((await arrive(1, 0)).handled, false);
  assert.equal(world.alarm, null);
});
