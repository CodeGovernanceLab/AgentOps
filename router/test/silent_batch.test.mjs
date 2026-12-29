import test from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import { ApprovalBatchStore, buildDecisionCardPayload } from "../src/index.js";
import { daily, deliverSilentCard } from "../src/notifications.js";
import { maybeBatchCard } from "../src/batch.js";

const head = pr => String(pr).repeat(40);

function makeEnv() {
  const data = new Map();
  const store = new ApprovalBatchStore({ storage: {
    get: async k => data.get(k),
    put: async (k, v) => { data.set(k, structuredClone(v)); },
    delete: async k => data.delete(k),
    list: async ({ prefix = "" } = {}) => new Map([...data].filter(([k]) => k.startsWith(prefix))),
    setAlarm: async () => {},
  } }, {});
  return {
    ALLOWED_OWNERS: "acme", COORDINATOR_LOGIN: "cgl-agent-coordinator", TELEGRAM_BOT_TOKEN: "bot-token",
    TELEGRAM_CHAT_ID: "1001", TELEGRAM_WEBHOOK_SECRET: "hook-secret", TELEGRAM_OWNER_USER_ID: "42",
    OWNER_APPROVAL_PAT_ACME: "acme-pat",
    APPROVAL_BATCH_STORE: { idFromName: n => n, get: () => ({ fetch: (url, init) => store.fetch(new Request(url, init)) }) },
  };
}

function makeWorld({ closed = [], failBatch = false } = {}) {
  const telegram = [];
  const fetchImpl = async (url, init = {}) => {
    const u = String(url);
    if (u.startsWith("https://api.telegram.org/")) {
      const body = JSON.parse(init.body);
      const method = u.split("/").pop();
      if (failBatch && /Batch approval/.test(body.text)) return Response.json({ ok: false }, { status: 400 });
      telegram.push({ method, ...body });
      return Response.json({ ok: true, result: { message_id: 500 + telegram.length } });
    }
    const pull = u.match(/\/pulls\/(\d)$/);
    if (pull) {
      const pr = Number(pull[1]);
      return Response.json({ state: closed.includes(pr) ? "closed" : "open", head: { sha: head(pr) }, labels: [{ name: "needs-human" }] });
    }
    if (u.includes("/comments")) return Response.json([]);
    if (u.includes("/check-runs")) {
      return Response.json({ total_count: 1, check_runs: [{ id: 1, name: "tests", status: "completed", conclusion: "success" }] });
    }
    return Response.json({ total_count: 1, statuses: [{ context: "risk-gate", state: "failure", description: "R2: needs owner-approved" }] });
  };
  return { telegram, fetchImpl, sends: () => telegram.filter(m => m.method === "sendMessage") };
}

function comment(pr, { tier = "YELLOW", urgency = "immediate", deploy = false } = {}) {
  const meta = { ci_passed: true, deploy, head_sha: head(pr), pr, repo: "acme/app", tier, urgency };
  return {
    action: "created",
    repository: { full_name: "acme/app", default_branch: "main" },
    issue: { number: pr, title: `Change ${pr}`, state: "open", labels: [], pull_request: {}, html_url: `https://github.com/acme/app/pull/${pr}` },
    comment: {
      user: { login: "cgl-agent-coordinator[bot]", type: "Bot" },
      body: ["@boss needs a human: risk-gate: R2: needs owner-approved.", "", "**Owner Decision Card**",
        `- **Notification tier**: ${tier}`, "- **CI checks**: 4 passed, 0 failed",
        "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges.", "",
        `<!-- agentops-decision ${JSON.stringify(meta)} -->`].join("\n"),
    },
  };
}

const silent = (env, world, pr, options) => deliverSilentCard(comment(pr, options), env, "en", world.fetchImpl);
const urgent = (env, world, pr) => maybeBatchCard(env, buildDecisionCardPayload(
  comment(pr, { tier: "RED" }), "cgl-agent-coordinator", "en", true), { fetchImpl: world.fetchImpl, locale: "en" });

test("the second medium-risk card forms one silent batch and retires the first card's buttons", async () => {
  const env = makeEnv();
  const world = makeWorld();
  for (const pr of [1, 2, 3]) assert.equal(await silent(env, world, pr), true);
  const [first, batch, ...more] = world.sends();
  assert.equal(more.length, 0, "the third one edits the batch");
  assert.match(first.text, /YELLOW · app #1/);
  assert.match(batch.text, /^🟡 Batch approval · 2 PRs/);
  assert.equal(batch.disable_notification, true);
  assert.deepEqual(batch.reply_markup.inline_keyboard.at(-1).map(b => b.text), ["✅ Approve all 2"]);
  const stripped = world.telegram.find(m => m.method === "editMessageReplyMarkup");
  assert.deepEqual([stripped.message_id, stripped.reply_markup], [501, { inline_keyboard: [] }]);
  assert.match(world.telegram.filter(m => m.method === "editMessageText").at(-1).text, /· 3 PRs/);
  assert.equal(await silent(env, world, 3), false, "one delivery per head");
});

test("a non-urgent RED card joins the same silent batch", async () => {
  const env = makeEnv();
  const world = makeWorld();
  await silent(env, world, 1);
  await silent(env, world, 2, { tier: "RED", urgency: "daily_digest" });
  const batch = world.sends()[1];
  assert.match(batch.text, /^🔴 Batch approval · 2 PRs/);
  assert.match(batch.text, /app #1 🟡/);
  assert.equal(batch.disable_notification, true);
});

test("an urgent card that joins a silent batch is announced with a new message", async () => {
  const env = makeEnv();
  const world = makeWorld();
  await silent(env, world, 1);
  await silent(env, world, 2);
  assert.equal((await urgent(env, world, 3)).handled, true);
  const [, old, announced, ...more] = world.sends();
  assert.equal(more.length, 0);
  assert.match(announced.text, /· 3 PRs/);
  assert.equal(announced.disable_notification, false);
  const retired = world.telegram.find(m => /Moved to a new batch/.test(m.text));
  assert.deepEqual(retired.reply_markup, { inline_keyboard: [] });
  assert.equal(retired.message_id, 500 + world.telegram.indexOf(old) + 1);
  // The batch now sounds already, so the next card edits it again.
  await silent(env, world, 4);
  assert.equal(world.sends().length, 3);
});

test("a release shares the card with a note, closed ones send nothing, and a failed batch falls back to a single card", async () => {
  const env = makeEnv();
  const world = makeWorld({ closed: [3] });
  await silent(env, world, 1);
  await silent(env, world, 2, { deploy: true });
  await silent(env, world, 3);
  assert.equal(world.sends().length, 2);
  assert.match(world.sends()[1].text, /Batch approval/);
  assert.match(world.sends()[1].text, /app #2 .*goes live after the merge/);

  const broken = makeWorld({ failBatch: true });
  const env2 = makeEnv();
  await silent(env2, broken, 1);
  assert.equal(await silent(env2, broken, 2), true);
  assert.match(broken.sends()[1].text, /app #2/);
  assert.match(broken.sends()[1].reply_markup.inline_keyboard[0][0].callback_data, /^a2:a:/);
});

test("a pull request that no longer fits into the shared card gets its own card", async () => {
  const env = makeEnv();
  const world = makeWorld();
  for (let n = 1; n <= 9; n++) await silent(env, world, n);
  assert.match(world.sends().at(-1).text, /app #9/);
  assert.match(world.sends().at(-1).reply_markup.inline_keyboard[0][0].callback_data, /^a2:a:/);
});

test("a Chinese daily card leads with the brief and keeps the title without one", async () => {
  for (const [brief, lead] of [["1) 收紧下单限额。 2) 风险：正常订单可能被拒；可一键回滚", "收紧下单限额"], ["", "Change 1"]]) {
    const env = { ...makeEnv(), TELEGRAM_LOCALE: "zh" };
    const world = makeWorld();
    const item = { repo: "acme/app", number: 1, head_sha: head(1), tier: "RED", title: "Change 1", brief, reason: "rule", required: ["tests"] };
    const body = JSON.stringify({ ts: Math.floor(Date.now() / 1000), chat: "1001", items: [item] });
    const signature = "sha256=" + createHmac("sha256", env.TELEGRAM_BOT_TOKEN).update("agentops-daily\n" + body).digest("hex");
    const request = new Request("https://router.example/daily", { method: "POST", body, headers: { "x-agentops-digest": signature } });
    assert.deepEqual((await (await daily(request, env, world.fetchImpl)).json()).handled, [0]);
    assert.equal(world.sends()[0].text.split("\n")[1], lead);
    assert.equal(/最坏情况：正常订单可能被拒$/m.test(world.sends()[0].text), Boolean(brief));
  }
});
