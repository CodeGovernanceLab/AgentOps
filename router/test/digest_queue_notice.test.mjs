import test from "node:test";
import assert from "node:assert/strict";
import { ApprovalBatchStore, buildDecisionCardPayload, buildSilentCard } from "../src/index.js";
import { deliverSilentCard } from "../src/notifications.js";

const HEAD_A = "a".repeat(40);
const HEAD_B = "b".repeat(40);

function makeStorage() {
  const data = new Map();
  return {
    get: async (k) => data.get(k),
    put: async (k, v) => { data.set(k, v); },
    delete: async (k) => data.delete(k),
    list: async ({ prefix = "" } = {}) => new Map([...data].filter(([k]) => k.startsWith(prefix))),
    setAlarm: async () => {},
  };
}

function makeEnv(store) {
  const ns = {
    idFromName: () => "singleton",
    get: () => ({ fetch: (url, init) => store.fetch(new Request(url, init)) }),
  };
  return {
    ALLOWED_OWNERS: "acme",
    COORDINATOR_LOGIN: "cgl-agent-coordinator",
    TELEGRAM_BOT_TOKEN: "bot-token",
    TELEGRAM_CHAT_ID: "1001",
    TELEGRAM_WEBHOOK_SECRET: "hook-secret",
    TELEGRAM_OWNER_USER_ID: "42",
    APPROVAL_BATCH_STORE: ns,
  };
}

function makeComment(opts = {}) {
  const {
    repo = "acme/app",
    pr = 127,
    head = HEAD_A,
    tier = "RED",
    urgency = "daily_digest",
    ciPassed = true,
    ciChecks = "5 passed, 0 failed",
    labels = [],
    state = "open",
  } = opts;
  const meta = JSON.stringify({
    ci_passed: ciPassed,
    deploy: false,
    head_sha: head,
    pr,
    repo,
    tier,
    urgency,
  });
  return {
    action: "created",
    repository: { full_name: repo, default_branch: "main" },
    issue: {
      number: pr,
      title: "Non-urgent RED PR",
      state,
      labels,
      pull_request: {},
      html_url: `https://github.com/${repo}/pull/${pr}`,
    },
    comment: {
      user: { login: "cgl-agent-coordinator[bot]", type: "Bot" },
      body: [
        "@boss needs a human: governance script update.",
        "",
        "**Owner Decision Card**",
        `- **Notification tier**: ${tier}`,
        `- **CI checks**: ${ciChecks}`,
        "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges.",
        "",
        `<!-- agentops-decision ${meta} -->`,
      ].join("\n"),
    },
  };
}

test("a decision that is not urgent is a silent card, never an immediate one", () => {
  for (const options of [{}, { tier: "YELLOW" }, { tier: "YELLOW", urgency: "immediate" }]) {
    const payload = makeComment(options);
    assert.equal(buildDecisionCardPayload(payload, "cgl-agent-coordinator", "en", true), null);
    const card = buildSilentCard(payload, "cgl-agent-coordinator", "en", true);
    assert.deepEqual([card.repo, card.pr, card.meta.head_sha, card.canApprove], ["acme/app", 127, HEAD_A, true]);
    assert.match(card.text, /governance script update/i);
  }
});

test("no silent card for urgent RED, GREEN, failing checks, or approved and closed pull requests", () => {
  const urgent = makeComment({ urgency: "immediate" });
  assert.ok(buildDecisionCardPayload(urgent, "cgl-agent-coordinator", "en", true));
  for (const payload of [urgent, makeComment({ tier: "GREEN" }), makeComment({ ciPassed: false }), makeComment({ ciChecks: "2 passed, 1 failed" }),
    makeComment({ labels: [{ name: "owner-approved" }] }), makeComment({ state: "closed" })]) {
    assert.equal(buildSilentCard(payload, "cgl-agent-coordinator", "en", true), null);
  }
});

test("one silent card with approval buttons per pull request head", async () => {
  const store = new ApprovalBatchStore({ storage: makeStorage() }, {});
  const env = makeEnv(store);
  const sent = [];
  const fetchMock = async (url, init) => {
    sent.push(JSON.parse(init.body));
    return Response.json({ ok: true, result: { message_id: 500 + sent.length } });
  };
  assert.equal(await deliverSilentCard(makeComment({ head: HEAD_A }), env, "en", fetchMock), true);
  assert.equal(await deliverSilentCard(makeComment({ head: HEAD_A }), env, "en", fetchMock), false);
  assert.equal(await deliverSilentCard(makeComment({ head: HEAD_B }), env, "zh", fetchMock), true);
  assert.equal(sent.length, 2);
  for (const message of sent) {
    assert.equal(message.disable_notification, true);
    assert.match(message.reply_markup.inline_keyboard[0][0].callback_data, /^a2:a:/);
  }
});
