import test from "node:test";
import assert from "node:assert/strict";
import { ApprovalBatchStore, buildDecisionCardPayload, buildDigestQueueNotice } from "../src/index.js";
import { deliverDigestQueueNotice } from "../src/notifications.js";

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

test("RED daily_digest decision builds a one-line notice and suppresses immediate card", () => {
  const payload = makeComment();
  assert.equal(buildDecisionCardPayload(payload, "cgl-agent-coordinator", "en", true), null);

  const en = buildDigestQueueNotice(payload, "cgl-agent-coordinator", "en");
  assert.deepEqual(en, {
    repo: "acme/app",
    pr: 127,
    head_sha: HEAD_A,
    text: "📋 acme/app#127 queued for the daily digest",
  });

  const zh = buildDigestQueueNotice(payload, "cgl-agent-coordinator", "zh");
  assert.equal(zh.text, "📋 acme/app#127 已加入每日汇总");
});

test("digest queue notice ignores immediate RED, YELLOW, failing CI, and already-approved PRs", () => {
  assert.equal(buildDigestQueueNotice(makeComment({ urgency: "immediate" })), null);
  assert.equal(buildDigestQueueNotice(makeComment({ tier: "YELLOW" })), null);
  assert.equal(buildDigestQueueNotice(makeComment({ ciPassed: false })), null);
  assert.equal(buildDigestQueueNotice(makeComment({ ciChecks: "2 passed, 1 failed" })), null);
  assert.equal(buildDigestQueueNotice(makeComment({ labels: [{ name: "owner-approved" }] })), null);
  assert.equal(buildDigestQueueNotice(makeComment({ state: "closed" })), null);
});

test("deliverDigestQueueNotice sends one silent Telegram message per PR head", async () => {
  const store = new ApprovalBatchStore({ storage: makeStorage() }, {});
  const env = makeEnv(store);
  const sent = [];
  const fetchMock = async (url, init) => {
    sent.push({ url, body: JSON.parse(init.body) });
    return new Response(JSON.stringify({ ok: true, result: { message_id: 500 + sent.length } }), { status: 200 });
  };

  assert.equal(await deliverDigestQueueNotice(makeComment({ head: HEAD_A }), env, "en", fetchMock), true);
  // Duplicate event for the same PR head is deduped.
  assert.equal(await deliverDigestQueueNotice(makeComment({ head: HEAD_A }), env, "en", fetchMock), false);
  assert.equal(sent.length, 1);
  assert.equal(sent[0].body.disable_notification, true);
  assert.equal(sent[0].body.disable_web_page_preview, true);
  assert.equal(sent[0].body.text, "📋 acme/app#127 queued for the daily digest");

  // A new head SHA is allowed to send one fresh silent notice.
  assert.equal(await deliverDigestQueueNotice(makeComment({ head: HEAD_B }), env, "zh", fetchMock), true);
  assert.equal(sent.length, 2);
  assert.equal(sent[1].body.disable_notification, true);
  assert.equal(sent[1].body.text, "📋 acme/app#127 已加入每日汇总");
});
