import test from "node:test";
import assert from "node:assert/strict";
import { generateKeyPairSync, createPublicKey, verify, createHmac } from "node:crypto";
import worker, { verifySignature, targets, telegramAlert, sendTelegramAlert, appJwt, dispatchAll, dispatchReconcile } from "../src/index.js";

const BUILDER = "cgl-agent-builder[bot]";
const REVIEWERS = "reviewer-a[bot] reviewer-b[bot]";
const OWNERS = "o";
const repo = { full_name: "o/r", default_branch: "main" };
const sign = (secret, body) => "sha256=" + createHmac("sha256", secret).update(body).digest("hex");

test("signature: accepts a valid HMAC, rejects others", async () => {
  const body = '{"a":1}';
  assert.equal(await verifySignature("s3cret", body, sign("s3cret", body)), true);
  assert.equal(await verifySignature("s3cret", body, sign("other", body)), false);
  assert.equal(await verifySignature("s3cret", body, null), false);
  assert.equal(await verifySignature("", body, sign("", body)), false);
});

test("targets: pull_request from the Builder only, not drafts", () => {
  const pr = { number: 7, draft: false, user: { login: BUILDER } };
  assert.deepEqual(targets("pull_request", { action: "labeled", repository: repo, pull_request: pr }, BUILDER, OWNERS), [{ repo: "o/r", ref: "7" }]);
  assert.deepEqual(targets("pull_request", { action: "labeled", repository: repo, pull_request: { ...pr, draft: true } }, BUILDER, OWNERS), []);
  assert.deepEqual(targets("pull_request", { action: "labeled", repository: repo, pull_request: { ...pr, user: { login: "someone" } } }, BUILDER, OWNERS), []);
  assert.deepEqual(targets("pull_request", { action: "synchronize", repository: repo, pull_request: pr }, BUILDER, OWNERS), []);
  assert.deepEqual(targets("pull_request", { action: "labeled", repository: repo, pull_request: pr }, "", OWNERS), [], "no builder login dispatches nothing");
});

test("targets: check_suite maps PRs, ignores default-branch suites (no Autoland loop)", () => {
  const suite = (s) => ({ action: "completed", repository: repo, check_suite: s });
  assert.deepEqual(targets("check_suite", suite({ conclusion: "success", pull_requests: [{ number: 3, base: { repo: { full_name: "o/r" } } }] }), "", OWNERS), [{ repo: "o/r", ref: "3" }]);
  assert.deepEqual(targets("check_suite", suite({ conclusion: "skipped", pull_requests: [{ number: 3, base: { repo: { full_name: "o/r" } } }] }), "", OWNERS), []);
  assert.deepEqual(targets("check_suite", suite({ conclusion: "neutral", pull_requests: [{ number: 3, base: { repo: { full_name: "o/r" } } }] }), "", OWNERS), []);
  assert.deepEqual(targets("check_suite", suite({ pull_requests: [], head_branch: "main", head_sha: "a".repeat(40) }), "", OWNERS), []);
  assert.deepEqual(targets("check_suite", suite({ pull_requests: [], head_branch: "feat/x", head_sha: "b".repeat(40) }), "", OWNERS), [{ repo: "o/r", ref: "b".repeat(40) }]);
});

test("targets: status only on success with a sha and relevant governance context", () => {
  assert.deepEqual(targets("status", { state: "success", context: "risk-gate", sha: "c".repeat(40), repository: repo }, "", OWNERS), [{ repo: "o/r", ref: "c".repeat(40) }]);
  assert.deepEqual(targets("status", { state: "success", context: "ai-review", sha: "c".repeat(40), repository: repo }, "", OWNERS), [{ repo: "o/r", ref: "c".repeat(40) }]);
  assert.deepEqual(targets("status", { state: "success", context: "pr-template", sha: "c".repeat(40), repository: repo }, "", OWNERS), []);
  assert.deepEqual(targets("status", { state: "pending", context: "risk-gate", sha: "c".repeat(40), repository: repo }, "", OWNERS), []);
  assert.deepEqual(targets("push", { repository: repo }, "", OWNERS), []);
  const onMain = { state: "success", context: "risk-gate", sha: "d".repeat(40), repository: repo, branches: [{ name: "main" }] };
  assert.deepEqual(targets("status", onMain, "", OWNERS), []);
});

test("targets: only allowed owners", () => {
  const ev = { state: "success", sha: "e".repeat(40), repository: repo };
  assert.deepEqual(targets("status", ev, "", "O, other"), [{ repo: "o/r", ref: "e".repeat(40) }]);
  assert.deepEqual(targets("status", ev, "", "someone-else"), []);
  assert.deepEqual(targets("status", ev, "", ""), [], "no allowlist dispatches nothing");
});

test("targets: reviews on Builder PRs only", () => {
  const ev = (login) => ({ action: "submitted", repository: repo, pull_request: { number: 8, user: { login } } });
  assert.deepEqual(targets("pull_request_review", ev(BUILDER), BUILDER, OWNERS), [{ repo: "o/r", ref: "8" }]);
  assert.deepEqual(targets("pull_request_review", ev("someone"), BUILDER, OWNERS), []);
});

test("targets: issue_comment dispatches only for PR review receipts from listed reviewers", () => {
  const commentEvent = (overrides = {}) => ({
    action: "created",
    repository: repo,
    issue: { number: 42, state: "open", user: { login: BUILDER }, pull_request: { url: "https://api.github.com/repos/o/r/pulls/42" } },
    comment: {
      user: { login: "reviewer-a[bot]", type: "Bot" },
      body: '<!-- ai-review-receipt:v1 {"review":{"status":"completed"}} -->\nLGTM',
    },
    ...overrides,
  });
  assert.deepEqual(targets("issue_comment", commentEvent(), BUILDER, OWNERS, REVIEWERS), [{ repo: "o/r", ref: "42" }]);
  assert.deepEqual(
    targets(
      "issue_comment",
      commentEvent({ action: "edited", comment: { user: { login: "reviewer-b[bot]", type: "Bot" }, body: "<!-- ai-review-receipt:v1 {} -->" } }),
      BUILDER,
      OWNERS,
      REVIEWERS,
    ),
    [{ repo: "o/r", ref: "42" }],
  );
  assert.deepEqual(targets("issue_comment", commentEvent({ action: "deleted" }), BUILDER, OWNERS, REVIEWERS), []);
  assert.deepEqual(
    targets("issue_comment", commentEvent({ issue: { number: 42, state: "open", user: { login: "someone" }, pull_request: {} } }), BUILDER, OWNERS, REVIEWERS),
    [],
    "non-builder PR does not dispatch",
  );
  assert.deepEqual(
    targets("issue_comment", commentEvent({ comment: { user: { login: "someone", type: "User" }, body: "<!-- ai-review-receipt:v1 {} -->" } }), BUILDER, OWNERS, REVIEWERS),
    [],
    "non-reviewer comment does not dispatch",
  );
  assert.deepEqual(targets("issue_comment", commentEvent(), BUILDER, OWNERS, ""), [], "empty reviewer allowlist dispatches nothing");
  assert.deepEqual(
    targets("issue_comment", commentEvent({ issue: { number: 42, state: "open", user: { login: BUILDER } } }), BUILDER, OWNERS, REVIEWERS),
    [],
    "non-PR issue comment does not dispatch",
  );
  assert.deepEqual(
    targets("issue_comment", commentEvent({ issue: { number: 42, state: "closed", user: { login: BUILDER }, pull_request: {} } }), BUILDER, OWNERS, REVIEWERS),
    [],
    "closed PR comment does not dispatch",
  );
  assert.deepEqual(
    targets("issue_comment", commentEvent({ comment: { user: { login: "reviewer-a[bot]", type: "Bot" }, body: "mentions ai-review-receipt in prose" } }), BUILDER, OWNERS, REVIEWERS),
    [],
    "comment without HTML receipt marker does not dispatch",
  );
  assert.deepEqual(targets("issue_comment", commentEvent(), BUILDER, "other", REVIEWERS), []);
});

test("appJwt: signs with a PKCS#1 GitHub App key", async () => {
  const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const pem = privateKey.export({ type: "pkcs1", format: "pem" });
  const jwt = await appJwt("42", pem, 1_700_000_000);
  const [h, c, s] = jwt.split(".");
  assert.equal(JSON.parse(Buffer.from(c, "base64url")).iss, "42");
  assert.ok(verify("sha256", Buffer.from(`${h}.${c}`), createPublicKey(privateKey), Buffer.from(s, "base64url")));
});

test("dispatchAll and fetch: one repository_dispatch per target, scoped token", async () => {
  const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const env = { DISPATCH_REPO: "cg/AgentOps", COORDINATOR_APP_ID: "1", COORDINATOR_PRIVATE_KEY: privateKey.export({ type: "pkcs1", format: "pem" }), WEBHOOK_SECRET: "w", BUILDER_LOGIN: BUILDER, ALLOWED_OWNERS: OWNERS };
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push([init.method, url.replace("https://api.github.com", ""), init.body ? JSON.parse(init.body) : null]);
    if (url.endsWith("/installation")) return new Response(JSON.stringify({ id: 9 }), { status: 200 });
    if (url.endsWith("/access_tokens")) return new Response(JSON.stringify({ token: "t" }), { status: 201 });
    return new Response(null, { status: 204 });
  };
  const body = JSON.stringify({ action: "completed", repository: repo, check_suite: { pull_requests: [{ number: 5, base: { repo: { full_name: "o/r" } } }] } });
  const req = new Request("https://router.example/", { method: "POST", body, headers: { "x-github-event": "check_suite", "x-hub-signature-256": sign("w", body) } });
  const res = await worker.fetch(req, env);
  assert.equal(res.status, 202);
  assert.deepEqual(calls[1][2], { repositories: ["AgentOps"], permissions: { contents: "write" } });
  assert.deepEqual(calls[2], ["POST", "/repos/cg/AgentOps/dispatches", { event_type: "autoland", client_payload: { repo: "o/r", ref: "5" } }]);
  const bad = new Request("https://router.example/", { method: "POST", body, headers: { "x-github-event": "check_suite", "x-hub-signature-256": sign("x", body) } });
  assert.equal((await worker.fetch(bad, env)).status, 401);
});

test("telegramAlert: alerts on non-PR workflow_run failures and needs-human PR labels only", () => {
  const wf = (overrides) => ({
    action: "completed",
    repository: repo,
    workflow_run: { name: "nightly-sync", event: "schedule", conclusion: "failure", head_branch: "main", html_url: "https://github.com/o/r/actions/runs/1", ...overrides },
  });
  const msg = telegramAlert("workflow_run", wf({}), OWNERS);
  assert.match(msg, /\[GitHub Actions 失败\] o\/r/);
  assert.match(msg, /nightly-sync \(schedule\)/);
  assert.equal(telegramAlert("workflow_run", wf({ conclusion: "success" }), OWNERS), null);
  assert.equal(telegramAlert("workflow_run", wf({ event: "pull_request" }), OWNERS), null);
  assert.equal(telegramAlert("workflow_run", wf({ event: "pull_request_target" }), OWNERS), null);
  assert.equal(telegramAlert("workflow_run", wf({}), "other"), null);

  const prPayload = {
    action: "labeled",
    label: { name: "needs-human" },
    repository: repo,
    pull_request: { number: 12, title: "Update workflow", user: { login: BUILDER }, html_url: "https://github.com/o/r/pull/12" },
  };
  const prMsg = telegramAlert("pull_request", prPayload, OWNERS);
  assert.match(prMsg, /\[PR 需人工处理\] o\/r#12/);
  assert.equal(telegramAlert("pull_request", { ...prPayload, label: { name: "autoland" } }, OWNERS), null);
});

test("sendTelegramAlert and fetch: forwards workflow_run failure without failing when unset", async () => {
  assert.equal(await sendTelegramAlert({}, "hello"), false);
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push([url, JSON.parse(init.body)]);
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  };
  const env = { WEBHOOK_SECRET: "w", ALLOWED_OWNERS: OWNERS, TELEGRAM_BOT_TOKEN: "tok123", TELEGRAM_CHAT_ID: "999" };
  const body = JSON.stringify({
    action: "completed",
    repository: repo,
    workflow_run: { name: "deploy", event: "push", conclusion: "failure", head_branch: "main", html_url: "https://github.com/o/r/actions/runs/2" },
  });
  const req = new Request("https://router.example/", { method: "POST", body, headers: { "x-github-event": "workflow_run", "x-hub-signature-256": sign("w", body) } });
  const res = await worker.fetch(req, env);
  assert.equal(res.status, 202);
  assert.equal(calls.length, 1);
  assert.equal(calls[0][0], "https://api.telegram.org/bottok123/sendMessage");
  assert.equal(calls[0][1].chat_id, "999");
});

test("fetch: issue_comment receipt dispatches autoland and ignores non-reviewer comments", async () => {
  const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const env = {
    DISPATCH_REPO: "cg/AgentOps",
    COORDINATOR_APP_ID: "1",
    COORDINATOR_PRIVATE_KEY: privateKey.export({ type: "pkcs1", format: "pem" }),
    WEBHOOK_SECRET: "w",
    BUILDER_LOGIN: BUILDER,
    ALLOWED_OWNERS: OWNERS,
    REVIEWER_LOGINS: REVIEWERS,
  };
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push([init.method, url.replace("https://api.github.com", ""), init.body ? JSON.parse(init.body) : null]);
    if (url.endsWith("/installation")) return new Response(JSON.stringify({ id: 9 }), { status: 200 });
    if (url.endsWith("/access_tokens")) return new Response(JSON.stringify({ token: "t" }), { status: 201 });
    return new Response(null, { status: 204 });
  };
  const receiptBody = JSON.stringify({
    action: "created",
    repository: repo,
    issue: { number: 199, state: "open", user: { login: BUILDER }, pull_request: {} },
    comment: { user: { login: "reviewer-a[bot]" }, body: "<!-- ai-review-receipt:v1 {} -->" },
  });
  const okReq = new Request("https://router.example/", {
    method: "POST",
    body: receiptBody,
    headers: { "x-github-event": "issue_comment", "x-hub-signature-256": sign("w", receiptBody) },
  });
  assert.equal((await worker.fetch(okReq, env)).status, 202);
  assert.deepEqual(calls[2], ["POST", "/repos/cg/AgentOps/dispatches", { event_type: "autoland", client_payload: { repo: "o/r", ref: "199" } }]);

  calls.length = 0;
  const ignoredBody = JSON.stringify({
    action: "created",
    repository: repo,
    issue: { number: 199, state: "open", user: { login: BUILDER }, pull_request: {} },
    comment: { user: { login: "human-user" }, body: "<!-- ai-review-receipt:v1 {} -->" },
  });
  const ignoredReq = new Request("https://router.example/", {
    method: "POST",
    body: ignoredBody,
    headers: { "x-github-event": "issue_comment", "x-hub-signature-256": sign("w", ignoredBody) },
  });
  assert.equal((await worker.fetch(ignoredReq, env)).status, 204);
  assert.equal(calls.length, 0);
});

test("scheduled and dispatchReconcile: dispatches autoland-reconcile without repo/ref", async () => {
  const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const env = {
    DISPATCH_REPO: "cg/AgentOps",
    COORDINATOR_APP_ID: "1",
    COORDINATOR_PRIVATE_KEY: privateKey.export({ type: "pkcs1", format: "pem" }),
  };
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push([init.method, url.replace("https://api.github.com", ""), init.body ? JSON.parse(init.body) : null]);
    if (url.endsWith("/installation")) return new Response(JSON.stringify({ id: 9 }), { status: 200 });
    if (url.endsWith("/access_tokens")) return new Response(JSON.stringify({ token: "t" }), { status: 201 });
    return new Response(null, { status: 204 });
  };
  await worker.scheduled({ cron: "23 * * * *" }, env);
  assert.deepEqual(calls[1][2], { repositories: ["AgentOps"], permissions: { contents: "write" } });
  assert.deepEqual(calls[2], [
    "POST",
    "/repos/cg/AgentOps/dispatches",
    { event_type: "autoland-reconcile", client_payload: { source: "router-cron", cron: "23 * * * *" } },
  ]);
  assert.equal("repo" in calls[2][2].client_payload, false);
  assert.equal("ref" in calls[2][2].client_payload, false);

  calls.length = 0;
  await dispatchReconcile(env, "", globalThis.fetch);
  assert.deepEqual(calls[2], [
    "POST",
    "/repos/cg/AgentOps/dispatches",
    { event_type: "autoland-reconcile", client_payload: { source: "router-cron" } },
  ]);
});
