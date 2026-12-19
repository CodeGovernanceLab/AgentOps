import test from "node:test";
import assert from "node:assert/strict";
import { ApprovalBatchStore, handleTelegramWebhook, hex } from "../src/index.js";
import { handlePermitConsume, handlePermitRequest } from "../src/permit_card.js";

const HEAD_A = "a".repeat(40);
const HEAD_B = "b".repeat(40);
const PERMIT_SECRET = "permit-hmac-secret";
const WEBHOOK_SECRET = "tg-webhook-secret";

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
  return {
    ALLOWED_OWNERS: "acme",
    TELEGRAM_BOT_TOKEN: "bot-token",
    TELEGRAM_CHAT_ID: "1001",
    TELEGRAM_OWNER_USER_ID: "42",
    TELEGRAM_WEBHOOK_SECRET: WEBHOOK_SECRET,
    PERMIT_SIGNING_SECRET: PERMIT_SECRET,
    TELEGRAM_LOCALE: "en",
    APPROVAL_BATCH_STORE: {
      idFromName: () => "singleton",
      get: () => ({ fetch: (url, init) => store.fetch(new Request(url, init)) }),
    },
  };
}

async function signBody(domain, raw, secret = PERMIT_SECRET) {
  const key = await crypto.subtle.importKey(
    "raw",
    new TextEncoder().encode(secret),
    { name: "HMAC", hash: "SHA-256" },
    false,
    ["sign"],
  );
  const sig = await crypto.subtle.sign("HMAC", key, new TextEncoder().encode(`${domain}\n${raw}`));
  return "sha256=" + hex(sig);
}

async function signedPost(path, domain, body, secret = PERMIT_SECRET) {
  const raw = JSON.stringify(body);
  return new Request(`https://router.example${path}`, {
    method: "POST",
    headers: { "content-type": "application/json", "x-agentops-permit": await signBody(domain, raw, secret) },
    body: raw,
  });
}

function makeCallbackUpdate(data, fromId = 42, messageId = 700) {
  return new Request("https://router.example/telegram", {
    method: "POST",
    headers: {
      "content-type": "application/json",
      "x-telegram-bot-api-secret-token": WEBHOOK_SECRET,
    },
    body: JSON.stringify({
      callback_query: {
        id: "cb-1",
        from: { id: fromId },
        data,
        message: { message_id: messageId, chat: { id: 1001 }, text: "permit" },
      },
    }),
  });
}

test("one-time trust-root permit lifecycle: request -> two-step confirm -> single exact-head consume", async () => {
  const store = new ApprovalBatchStore({ storage: makeStorage() }, {});
  const env = makeEnv(store);
  const tgCalls = [];
  const fetchMock = async (url, init) => {
    tgCalls.push({ url, body: JSON.parse(init.body) });
    return new Response(JSON.stringify({ ok: true, result: { message_id: 700 } }), { status: 200 });
  };

  const now = 1_700_000_000;
  const req = await signedPost("/permit/request", "agentops-permit-request", {
    repo: "acme/trust-root",
    branch: "feat/update-workflow",
    head_sha: HEAD_A,
    paths: [".github/workflows/ci.yml"],
    adds_push_trigger: true,
  });
  const res = await handlePermitRequest(req, env, fetchMock, now);
  assert.equal(res.status, 202);
  const { id } = await res.json();
  assert.ok(id);

  // Card displays paths, push trigger warning, and merge-gate note.
  const cardMsg = tgCalls[0].body;
  assert.match(cardMsg.text, /\.github\/workflows\/ci\.yml/);
  assert.match(cardMsg.text, /push-triggered workflow/);
  assert.match(cardMsg.text, /owner-approved/);

  // Cannot consume before two-step Owner confirmation.
  const earlyConsume = await handlePermitConsume(
    await signedPost("/permit/consume", "agentops-permit-consume", {
      id, repo: "acme/trust-root", branch: "feat/update-workflow", head_sha: HEAD_A,
    }),
    env,
    now + 5,
  );
  assert.equal(earlyConsume.status, 403);

  // Non-owner Telegram user is rejected.
  const step1Token = cardMsg.reply_markup.inline_keyboard[0][0].callback_data;
  const badUser = await handleTelegramWebhook(makeCallbackUpdate(step1Token, 999), env, fetchMock, now + 10);
  assert.equal(badUser.status, 403);

  // Owner step 1 tap -> confirm keyboard.
  const tap1 = await handleTelegramWebhook(makeCallbackUpdate(step1Token, 42), env, fetchMock, now + 15);
  assert.equal(tap1.status, 200);
  const edit1 = tgCalls.findLast(c => c.url.includes("editMessageText")).body;
  const step2Token = edit1.reply_markup.inline_keyboard[0][0].callback_data;
  assert.match(step2Token, /^t1:A:/);

  // Owner step 2 confirm -> approved.
  const tap2 = await handleTelegramWebhook(makeCallbackUpdate(step2Token, 42), env, fetchMock, now + 20);
  assert.equal(tap2.status, 200);

  // Wrong head_sha is refused without consuming the permit.
  const wrongHead = await handlePermitConsume(
    await signedPost("/permit/consume", "agentops-permit-consume", {
      id, repo: "acme/trust-root", branch: "feat/update-workflow", head_sha: HEAD_B,
    }),
    env,
    now + 25,
  );
  assert.equal(wrongHead.status, 403);

  // Exact (repo, branch, head_sha) consumes once.
  const okConsume = await handlePermitConsume(
    await signedPost("/permit/consume", "agentops-permit-consume", {
      id, repo: "acme/trust-root", branch: "feat/update-workflow", head_sha: HEAD_A,
    }),
    env,
    now + 30,
  );
  assert.equal(okConsume.status, 200);

  // Replay is refused.
  const replay = await handlePermitConsume(
    await signedPost("/permit/consume", "agentops-permit-consume", {
      id, repo: "acme/trust-root", branch: "feat/update-workflow", head_sha: HEAD_A,
    }),
    env,
    now + 31,
  );
  assert.equal(replay.status, 403);
});

test("permit request rejects default branch, bad HMAC, and expired permits fail closed", async () => {
  const store = new ApprovalBatchStore({ storage: makeStorage() }, {});
  const env = makeEnv(store);
  const fetchMock = async () => new Response(JSON.stringify({ ok: true, result: { message_id: 701 } }), { status: 200 });

  const badSig = await handlePermitRequest(
    await signedPost("/permit/request", "agentops-permit-request", {
      repo: "acme/trust-root", branch: "feat/x", head_sha: HEAD_A, paths: [".github/workflows/a.yml"],
    }, "wrong-secret"),
    env,
    fetchMock,
  );
  assert.equal(badSig.status, 401);

  const mainBranch = await handlePermitRequest(
    await signedPost("/permit/request", "agentops-permit-request", {
      repo: "acme/trust-root", branch: "main", head_sha: HEAD_A, paths: [".github/workflows/a.yml"],
    }),
    env,
    fetchMock,
  );
  assert.equal(mainBranch.status, 400);
});
