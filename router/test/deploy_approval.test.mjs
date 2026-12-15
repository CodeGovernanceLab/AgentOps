import test from "node:test";
import assert from "node:assert/strict";
import {
  buildDeployInitialKeyboard,
  handleTelegramWebhook,
  resetRuntimeAlertState,
  resolveDeploymentApprovalAlert,
  signDeployCallback,
  verifyDeployCallback,
} from "../src/index.js";

const REPO = "QuantStrategyLab/QuantRuntimeSettings";
const RUN_ID = 987654321;
const ENV_ID = 30778871722;
const ENV_NAME = "runtime-strategy-switch-deploy-approval";
const HEAD_SHA = "768b6bef4a8b8a519e5c1328c53af6b9118fcc85";
const PREV_SHA = "1111111111111111111111111111111111111111";

function waitingPayload(over = {}) {
  return {
    action: "waiting",
    repository: { full_name: REPO, default_branch: "main" },
    sender: { login: "cgl-agent-coordinator[bot]" },
    workflow_job: {
      id: 555001,
      run_id: RUN_ID,
      name: "Approve strategy switch console deploy",
      workflow_name: "Deploy Strategy Switch Console",
      head_sha: HEAD_SHA,
      head_branch: "main",
      html_url: `https://github.com/${REPO}/actions/runs/${RUN_ID}/job/555001`,
    },
    ...over,
  };
}

function makeEnv(extra = {}) {
  return {
    ALLOWED_OWNERS: "QuantStrategyLab CodeGovernanceLab",
    OWNER_LOGIN: "Pigbibi",
    TELEGRAM_BOT_TOKEN: "tg-bot-token",
    TELEGRAM_CHAT_ID: "1001",
    TELEGRAM_OWNER_USER_ID: "2002",
    TELEGRAM_WEBHOOK_SECRET: "wh-sec-deploy",
    TELEGRAM_LOCALE: "zh",
    OWNER_APPROVAL_PAT_QUANTSTRATEGYLAB: "qsl-pat-secret",
    ...extra,
  };
}

function makeFakeGhFetch(routes) {
  return async (url, init = {}) => {
    const method = (init.method || "GET").toUpperCase();
    const path = url.replace("https://api.github.com", "");
    const key = `${method} ${path}`;
    const handler = routes[key] ?? routes[path];
    if (!handler) {
      return new Response(JSON.stringify({ message: `unmocked ${key}` }), { status: 404 });
    }
    const res = typeof handler === "function" ? handler(init) : handler;
    const isEnvelope = res && typeof res === "object" && typeof res.status === "number" && "body" in res;
    const status = isEnvelope ? res.status : 200;
    const body = isEnvelope ? res.body : res;
    return new Response(JSON.stringify(body), {
      status,
      headers: { "content-type": "application/json" },
    });
  };
}

test("resolveDeploymentApprovalAlert sends ONE card with repo, workflow, env, commit, merged PRs, and actor, and dedupes", async () => {
  resetRuntimeAlertState();
  const fakeFetch = makeFakeGhFetch({
    [`GET /repos/${REPO}/actions/runs/${RUN_ID}`]: {
      id: RUN_ID,
      name: "Deploy Strategy Switch Console",
      workflow_id: 42,
      status: "waiting",
      conclusion: null,
      head_sha: HEAD_SHA,
      head_branch: "main",
      head_commit: { message: "ci(console): require Owner approval env (#1437)\n\nbody" },
      triggering_actor: { login: "cgl-agent-coordinator[bot]" },
      html_url: `https://github.com/${REPO}/actions/runs/${RUN_ID}`,
    },
    [`GET /repos/${REPO}/actions/runs/${RUN_ID}/pending_deployments`]: [
      {
        environment: { id: ENV_ID, name: ENV_NAME },
        reviewers: [{ type: "User", reviewer: { id: 20649888, login: "Pigbibi" } }],
      },
    ],
    [`GET /repos/${REPO}/commits/${HEAD_SHA}/pulls`]: [
      { number: 1437, title: "ci(console): require Owner approval env", merged_at: "2026-12-15T00:00:00Z" },
    ],
    [`GET /repos/${REPO}/actions/workflows/42/runs?branch=main&status=success&per_page=5`]: {
      workflow_runs: [{ id: 100, head_sha: PREV_SHA }],
    },
    [`GET /repos/${REPO}/compare/${PREV_SHA}...${HEAD_SHA}`]: {
      commits: [
        { commit: { message: "feat(console): add telegram readonly status (#1430)" } },
        { commit: { message: "ci(console): require Owner approval env (#1437)" } },
      ],
    },
  });

  const env = makeEnv();
  const card = await resolveDeploymentApprovalAlert(env, waitingPayload(), fakeFetch, "zh", true, 1_750_000_000_000);
  assert.ok(card);
  assert.equal(card.kind, "deploy");
  assert.equal(card.runId, RUN_ID);
  assert.equal(card.envId, ENV_ID);
  assert.match(card.text, /QuantStrategyLab\/QuantRuntimeSettings/);
  assert.match(card.text, /Deploy Strategy Switch Console/);
  assert.match(card.text, /runtime-strategy-switch-deploy-approval/);
  assert.match(card.text, /768b6be/);
  assert.match(card.text, /#1437/);
  assert.match(card.text, /#1430/);
  assert.match(card.text, /cgl-agent-coordinator\[bot\]/);
  assert.match(card.text, new RegExp(`https://github\\.com/${REPO}/actions/runs/${RUN_ID}`));

  // Buttons fit within Telegram's 64-byte callback_data limit.
  const kb = await buildDeployInitialKeyboard(card, env.TELEGRAM_WEBHOOK_SECRET, 1_750_000_000);
  assert.equal(kb.inline_keyboard[0].length, 2);
  for (const btn of kb.inline_keyboard[0]) {
    assert.ok(btn.callback_data.length <= 64, `callback_data too long: ${btn.callback_data.length}`);
  }

  // Duplicate waiting webhook for the same run + env sends NO second card.
  const dup = await resolveDeploymentApprovalAlert(env, waitingPayload(), fakeFetch, "zh", true, 1_750_000_010_000);
  assert.equal(dup, null);
});

test("resolveDeploymentApprovalAlert suppresses cancelled, already approved, non-owner-reviewer, and non-allowed-org runs", async () => {
  const env = makeEnv();

  // 1) Cancelled run -> no card.
  resetRuntimeAlertState();
  const cancelledFetch = makeFakeGhFetch({
    [`GET /repos/${REPO}/actions/runs/${RUN_ID}`]: { id: RUN_ID, status: "completed", conclusion: "cancelled", head_sha: HEAD_SHA },
    [`GET /repos/${REPO}/actions/runs/${RUN_ID}/pending_deployments`]: [
      { environment: { id: ENV_ID, name: ENV_NAME }, reviewers: [{ type: "User", reviewer: { login: "Pigbibi" } }] },
    ],
  });
  assert.equal(await resolveDeploymentApprovalAlert(env, waitingPayload(), cancelledFetch, "en", true), null);

  // 2) Already approved (empty pending_deployments) -> no card.
  resetRuntimeAlertState();
  const approvedFetch = makeFakeGhFetch({
    [`GET /repos/${REPO}/actions/runs/${RUN_ID}`]: { id: RUN_ID, status: "in_progress", conclusion: null, head_sha: HEAD_SHA },
    [`GET /repos/${REPO}/actions/runs/${RUN_ID}/pending_deployments`]: [],
  });
  assert.equal(await resolveDeploymentApprovalAlert(env, waitingPayload(), approvedFetch, "en", true), null);

  // 3) Owner is NOT a required reviewer -> no card.
  resetRuntimeAlertState();
  const otherReviewerFetch = makeFakeGhFetch({
    [`GET /repos/${REPO}/actions/runs/${RUN_ID}`]: { id: RUN_ID, status: "waiting", conclusion: null, head_sha: HEAD_SHA },
    [`GET /repos/${REPO}/actions/runs/${RUN_ID}/pending_deployments`]: [
      { environment: { id: ENV_ID, name: ENV_NAME }, reviewers: [{ type: "User", reviewer: { login: "someone-else" } }] },
    ],
  });
  assert.equal(await resolveDeploymentApprovalAlert(env, waitingPayload(), otherReviewerFetch, "en", true), null);

  // 4) Repo org not in ALLOWED_OWNERS -> no card.
  resetRuntimeAlertState();
  const alien = waitingPayload({ repository: { full_name: "OtherOrg/OtherRepo", default_branch: "main" } });
  assert.equal(await resolveDeploymentApprovalAlert(env, alien, otherReviewerFetch, "en", true), null);
});

test("Telegram deploy approval enforces two-step confirm, Owner-only check, expiry, head/run binding, and calls pending_deployments", async () => {
  resetRuntimeAlertState();
  const secret = "wh-sec-deploy";
  const nowSec = 1_750_000_000;
  const env = makeEnv({ TELEGRAM_WEBHOOK_SECRET: secret, TELEGRAM_LOCALE: "en" });

  const cardText = [
    `🚀 [DEPLOY] Deploy approval needed · QuantRuntimeSettings #${RUN_ID}`,
    `Repo: ${REPO}`,
    "Workflow: Deploy Strategy Switch Console",
    `Environment: ${ENV_NAME}`,
    `Commit: ${HEAD_SHA.slice(0, 7)} (ci(console): require Owner approval env)`,
    "Merged PRs: #1437 ci(console): require Owner approval env",
    "Triggered by: cgl-agent-coordinator[bot]",
    `🔗 https://github.com/${REPO}/actions/runs/${RUN_ID}`,
  ].join("\n");

  const kb = await buildDeployInitialKeyboard(
    { kind: "deploy", repo: REPO, runId: RUN_ID, envId: ENV_ID, envName: ENV_NAME, headSha: HEAD_SHA, url: `https://github.com/${REPO}/actions/runs/${RUN_ID}`, locale: "en" },
    secret,
    nowSec,
  );
  const approveStep1 = kb.inline_keyboard[0][0].callback_data;
  const rejectStep1 = kb.inline_keyboard[0][1].callback_data;

  // Verify token fails on wrong runId or tampered signature.
  assert.equal((await verifyDeployCallback(secret, approveStep1, REPO, RUN_ID + 1, nowSec)).ok, false);
  assert.equal((await verifyDeployCallback(secret, approveStep1.slice(0, -1) + (approveStep1.endsWith("0") ? "1" : "0"), REPO, RUN_ID, nowSec)).ok, false);

  const calls = [];
  let liveRunState = { id: RUN_ID, status: "waiting", conclusion: null, head_sha: HEAD_SHA };
  let livePending = [{ environment: { id: ENV_ID, name: ENV_NAME } }];
  const fakeFetch = async (url, init = {}) => {
    const method = (init.method || "GET").toUpperCase();
    const parsedBody = init.body ? JSON.parse(init.body) : null;
    calls.push({ url, method, auth: init.headers?.authorization || "", body: parsedBody });
    if (url.startsWith("https://api.telegram.org/")) {
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    }
    if (url.endsWith(`/actions/runs/${RUN_ID}`) && method === "GET") {
      return new Response(JSON.stringify(liveRunState), { status: 200 });
    }
    if (url.endsWith(`/actions/runs/${RUN_ID}/pending_deployments`) && method === "GET") {
      return new Response(JSON.stringify(livePending), { status: 200 });
    }
    if (url.endsWith(`/actions/runs/${RUN_ID}/pending_deployments`) && method === "POST") {
      return new Response(JSON.stringify([{ id: 1 }]), { status: 200 });
    }
    return new Response("{}", { status: 404 });
  };

  const makeCbReq = (data, text, userId = 2002) =>
    new Request("https://router.example/telegram", {
      method: "POST",
      headers: { "content-type": "application/json", "x-telegram-bot-api-secret-token": secret },
      body: JSON.stringify({
        callback_query: { id: "cb-dep", from: { id: userId }, data, message: { message_id: 9, chat: { id: 1001 }, text } },
      }),
    });

  // 1) Non-owner is blocked (403) with zero GitHub calls.
  const denied = await handleTelegramWebhook(makeCbReq(approveStep1, cardText, 9999), env, fakeFetch, nowSec);
  assert.equal(denied.status, 403);
  assert.equal(calls.filter((c) => c.url.includes("api.github.com")).length, 0);

  // 2) Step 1 Approve -> shows 2-step confirmation, zero GitHub writes.
  calls.length = 0;
  await handleTelegramWebhook(makeCbReq(approveStep1, cardText), env, fakeFetch, nowSec);
  assert.equal(calls.filter((c) => c.url.includes("api.github.com")).length, 0);
  const step1Edit = calls.find((c) => c.url.endsWith("/editMessageText")).body;
  assert.match(step1Edit.text, /TWO-STEP CONFIRMATION · APPROVE DEPLOY/);
  const confirmApproveData = step1Edit.reply_markup.inline_keyboard[0][0].callback_data;
  const cancelData = step1Edit.reply_markup.inline_keyboard[0][1].callback_data;

  // 3) Cancel restores initial card + buttons.
  calls.length = 0;
  await handleTelegramWebhook(makeCbReq(cancelData, step1Edit.text), env, fakeFetch, nowSec + 10);
  const restored = calls.find((c) => c.url.endsWith("/editMessageText")).body;
  assert.equal(restored.text, cardText);
  assert.equal(restored.reply_markup.inline_keyboard[0].length, 2);

  // 4) Expired confirmation (> 5 min) -> rejected, zero GitHub calls.
  calls.length = 0;
  await handleTelegramWebhook(makeCbReq(confirmApproveData, step1Edit.text), env, fakeFetch, nowSec + 301);
  assert.equal(calls.filter((c) => c.url.includes("api.github.com")).length, 0);
  assert.match(calls.find((c) => c.url.endsWith("/answerCallbackQuery")).body.text, /expired/i);

  // 5) Step 2 Confirm Approve -> calls POST /pending_deployments with per-org PAT and state=approved.
  calls.length = 0;
  await handleTelegramWebhook(makeCbReq(confirmApproveData, step1Edit.text), env, fakeFetch, nowSec + 30);
  const postApprove = calls.find((c) => c.method === "POST" && c.url.endsWith(`/actions/runs/${RUN_ID}/pending_deployments`));
  assert.ok(postApprove);
  assert.equal(postApprove.auth, "Bearer qsl-pat-secret");
  assert.deepEqual(postApprove.body.environment_ids, [ENV_ID]);
  assert.equal(postApprove.body.state, "approved");

  // 6) Reject flow -> Step 1 then Step 2 calls POST /pending_deployments with state=rejected.
  calls.length = 0;
  await handleTelegramWebhook(makeCbReq(rejectStep1, cardText), env, fakeFetch, nowSec);
  const rejectEdit = calls.find((c) => c.url.endsWith("/editMessageText")).body;
  assert.match(rejectEdit.text, /TWO-STEP CONFIRMATION · REJECT DEPLOY/);
  const confirmRejectData = rejectEdit.reply_markup.inline_keyboard[0][0].callback_data;

  calls.length = 0;
  await handleTelegramWebhook(makeCbReq(confirmRejectData, rejectEdit.text), env, fakeFetch, nowSec + 20);
  const postReject = calls.find((c) => c.method === "POST" && c.url.endsWith(`/actions/runs/${RUN_ID}/pending_deployments`));
  assert.ok(postReject);
  assert.deepEqual(postReject.body.environment_ids, [ENV_ID]);
  assert.equal(postReject.body.state, "rejected");

  // 7) Already approved / cancelled before Step 2 -> refuses and makes zero POST calls.
  livePending = [];
  calls.length = 0;
  await handleTelegramWebhook(makeCbReq(confirmApproveData, step1Edit.text), env, fakeFetch, nowSec + 25);
  assert.equal(calls.filter((c) => c.method === "POST" && c.url.includes("api.github.com")).length, 0);
  assert.match(calls.find((c) => c.url.endsWith("/editMessageText")).body.text, /no longer waiting/i);

  // 8) Head SHA mismatch before Step 2 -> refuses and makes zero POST calls.
  livePending = [{ environment: { id: ENV_ID, name: ENV_NAME } }];
  liveRunState = { id: RUN_ID, status: "waiting", conclusion: null, head_sha: "f".repeat(40) };
  calls.length = 0;
  await handleTelegramWebhook(makeCbReq(confirmApproveData, step1Edit.text), env, fakeFetch, nowSec + 25);
  assert.equal(calls.filter((c) => c.method === "POST" && c.url.includes("api.github.com")).length, 0);
  assert.match(calls.find((c) => c.url.endsWith("/editMessageText")).body.text, /head changed/i);

  // 9) Run cancelled before Step 2 -> refuses and makes zero POST calls.
  liveRunState = { id: RUN_ID, status: "completed", conclusion: "cancelled", head_sha: HEAD_SHA };
  calls.length = 0;
  await handleTelegramWebhook(makeCbReq(confirmApproveData, step1Edit.text), env, fakeFetch, nowSec + 25);
  assert.equal(calls.filter((c) => c.method === "POST" && c.url.includes("api.github.com")).length, 0);
  assert.match(calls.find((c) => c.url.endsWith("/editMessageText")).body.text, /no longer waiting/i);
});

test("ghPat catches network/read errors and logs only operation name, status, and fixed message (never exception text)", async () => {
  const secret = "wh-sec-deploy";
  const nowSec = 1_750_000_000;
  const env = makeEnv({ TELEGRAM_WEBHOOK_SECRET: secret, TELEGRAM_LOCALE: "en" });
  const sentinel = "SUPER_SECRET_EXCEPTION_TEXT_DO_NOT_LOG";
  const cardText = [
    `🚀 [DEPLOY] Deploy approval needed · QuantRuntimeSettings #${RUN_ID}`,
    `Repo: ${REPO}`,
    `Environment: ${ENV_NAME}`,
    `🔗 https://github.com/${REPO}/actions/runs/${RUN_ID}`,
  ].join("\n");
  const confirmData = await signDeployCallback(secret, "A", REPO, RUN_ID, ENV_ID, HEAD_SHA, nowSec + 120);

  const errLogs = [];
  const origError = console.error;
  console.error = (...args) => errLogs.push(args.join(" "));
  try {
    const tgAnswers = [];
    const throwingFetch = async (url, init = {}) => {
      if (url.startsWith("https://api.telegram.org/")) {
        tgAnswers.push(JSON.parse(init.body));
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      throw new Error(`network boom: ${sentinel}`);
    };
    const req = new Request("https://router.example/telegram", {
      method: "POST",
      headers: { "content-type": "application/json", "x-telegram-bot-api-secret-token": secret },
      body: JSON.stringify({
        callback_query: { id: "cb-err", from: { id: 2002 }, data: confirmData, message: { message_id: 9, chat: { id: 1001 }, text: cardText } },
      }),
    });
    const res = await handleTelegramWebhook(req, env, throwingFetch, nowSec);
    assert.equal(res.status, 200);
    assert.equal(tgAnswers.length, 1);
    assert.match(tgAnswers[0].text, /GitHub API error \(0\)/);
    assert.equal(errLogs.length, 1);
    assert.equal(errLogs[0], "ghPat op=deploy_get_run status=0 msg=request failed");
    assert.ok(!errLogs[0].includes(sentinel));
  } finally {
    console.error = origError;
  }
});
