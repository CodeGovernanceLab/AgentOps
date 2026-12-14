import { readFileSync } from "node:fs";
import test from "node:test";
import assert from "node:assert/strict";
import { generateKeyPairSync, createPublicKey, verify, createHmac } from "node:crypto";
import worker, {
  verifySignature,
  targets,
  autofixTargets,
  buildDecisionCardPayload,
  buildInitialKeyboard,
  handleTelegramWebhook,
  shouldAlertWorkflowRun,
  signCallback,
  telegramAlert,
  verifyCallback,
  sendTelegramAlert,
  appJwt,
  dispatchAll,
  dispatchReconcile,
  evaluateAutolandWatchdog,
  checkAutolandWatchdog,
} from "../src/index.js";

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

test("telegramAlert: critical workflow_run failures and Autoland decision cards only", () => {
  const wf = (overrides) => ({
    action: "completed",
    repository: repo,
    workflow_run: { name: "Deploy production", event: "push", conclusion: "failure", head_branch: "main", html_url: "https://github.com/o/r/actions/runs/1", ...overrides },
  });
  const enMsg = telegramAlert("workflow_run", wf({}), OWNERS);
  assert.match(enMsg, /Critical Actions failed · o\/r/);
  assert.match(enMsg, /Deploy production \(event: push/);
  assert.match(enMsg, /Next step:/);
  const zhMsg = telegramAlert("workflow_run", wf({}), OWNERS, undefined, "", "zh");
  assert.match(zhMsg, /关键 Actions 失败 · o\/r/);
  assert.match(zhMsg, /Deploy production（触发: push/);
  assert.match(zhMsg, /你要做:/);
  const sfMsg = telegramAlert("workflow_run", wf({ name: "Autoland", event: "repository_dispatch", conclusion: "startup_failure" }), OWNERS, undefined, "", "zh");
  assert.match(sfMsg, /结论: startup_failure/);
  // Background best-effort workers and routine non-critical workflows stay quiet.
  assert.equal(telegramAlert("workflow_run", wf({ name: "Builder autofix", event: "repository_dispatch" }), OWNERS), null);
  assert.equal(telegramAlert("workflow_run", wf({ name: "Daily digest", event: "schedule" }), OWNERS), null);
  assert.equal(telegramAlert("workflow_run", wf({ name: "nightly-sync", event: "schedule" }), OWNERS), null);
  assert.equal(shouldAlertWorkflowRun({ name: "nightly-sync", event: "schedule", conclusion: "failure" }, "nightly-sync"), true);
  assert.equal(telegramAlert("workflow_run", wf({ conclusion: "success" }), OWNERS), null);
  assert.equal(telegramAlert("workflow_run", wf({ event: "pull_request" }), OWNERS), null);
  assert.equal(telegramAlert("workflow_run", wf({ event: "pull_request_target" }), OWNERS), null);
  assert.equal(telegramAlert("workflow_run", wf({}), "other"), null);

  // The needs-human label alone no longer alerts: the decision card carries the details.
  const labeled = { action: "labeled", label: { name: "needs-human" }, repository: repo,
    pull_request: { number: 12, title: "Update workflow", user: { login: BUILDER }, html_url: "https://github.com/o/r/pull/12" } };
  assert.equal(telegramAlert("pull_request", labeled, OWNERS), null);

  const card = [
    "@boss needs a human: changes owner paths: .github/CODEOWNERS.",
    "",
    "**Owner Decision Card**",
    "- **Independent diff brief**: Tightens live risk threshold; touches CODEOWNERS; tests pass",
    "- **Author note**: Author explanation here",
    "- **Sensitive files**: `.github/CODEOWNERS`",
    "- **Diff scope**: 23 file(s) (+10/-6691)",
    "- **CI checks**: 8 passed, 0 failed",
    "- **AI review**: clean (0 blocking findings)",
    "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges. Rollback via single `git revert` of squash commit.",
  ].join("\n");
  const ev = (over = {}) => ({ action: "created", repository: repo,
    issue: { number: 12, title: "Retire monitor", pull_request: {}, html_url: "https://github.com/o/r/pull/12" },
    comment: { user: { login: "cgl-agent-coordinator[bot]", type: "Bot" }, body: card }, ...over });
  const mEn = telegramAlert("issue_comment", ev(), OWNERS);
  assert.match(mEn, /Action needed · r #12/);
  assert.match(mEn, /📌 What it does\nTightens live risk threshold/);
  assert.match(mEn, /⚠️ Biggest risk\ntouches CODEOWNERS/);
  assert.match(mEn, /💡 Recommendation\ntests pass/);
  assert.doesNotMatch(mEn, /Author note: Author explanation here/);
  const m = telegramAlert("issue_comment", ev(), OWNERS, undefined, "", "zh");
  assert.match(m, /需要你拍板 · r #12/);
  assert.match(m, /原因：改动了受保护路径/);
  assert.doesNotMatch(m, /\(changes owner paths/);
  assert.doesNotMatch(m, /^Head:/m);
  assert.match(m, /📌 干了什么\nTightens live risk threshold/);
  assert.match(m, /📎 体检：CI 8过 · 改 23 个文件 \(\+10\/-6691\)/);
  assert.match(m, /🔗 https:\/\/github.com\/o\/r\/pull\/12$/);
  const stuck = telegramAlert("issue_comment", ev({ comment: { user: { login: "cgl-agent-coordinator[bot]", type: "Bot" },
    body: "@boss needs a human: no progress (same failure on 3 consecutive pushes).\n\n- **Action / rollback**: Review blockers below and push fix or comment guidance." } }), OWNERS, undefined, "", "zh");
  assert.match(stuck, /AI 多轮修复没有进展/);
  assert.match(stuck, /查看阻塞原因后决定暂缓/);
  // Other commenters, edits and non-escalation comments are ignored.
  assert.equal(telegramAlert("issue_comment", ev({ comment: { user: { login: "someone", type: "User" }, body: card } }), OWNERS), null);
  assert.equal(telegramAlert("issue_comment", ev({ action: "edited" }), OWNERS), null);
  assert.equal(telegramAlert("issue_comment", ev({ comment: { user: { login: "cgl-agent-coordinator[bot]", type: "Bot" }, body: "**Autoland:** merged" } }), OWNERS), null);
});

test("telegramAlert: parses the card Autoland generates, honors login and owner allowlist", () => {
  const card = readFileSync(new URL("./fixtures/decision-card.md", import.meta.url), "utf8");
  const ev = (login = "cgl-agent-coordinator[bot]", r = repo) => ({ action: "created", repository: r,
    issue: { number: 7, title: "x".repeat(500), pull_request: {}, html_url: "https://github.com/o/r/pull/7" },
    comment: { user: { login, type: "Bot" }, body: card } });
  const m = telegramAlert("issue_comment", ev(), OWNERS, undefined, "", "zh");
  assert.match(m, /原因：改动了受保护路径/);
  assert.match(m, /📎 体检：CI 1过 · 改 4 个文件 \(\+82\/-15\)/);
  assert.match(m, /👉 操作：点下方按钮（二步确认）/);
  assert.match(
    telegramAlert("issue_comment", ev("agentops-coordinator[bot]"), OWNERS, "agentops-coordinator", "", "zh"),
    /需要你拍板 · r #7/,
    "COORDINATOR_LOGIN without [bot] matches GitHub bot login",
  );
  assert.match(
    telegramAlert("issue_comment", ev("agentops-coordinator[bot]"), OWNERS, "agentops-coordinator[bot]", "", "en"),
    /Action needed · r #7/,
    "COORDINATOR_LOGIN with [bot] matches GitHub bot login",
  );
  assert.equal(
    telegramAlert("issue_comment", ev("other-bot[bot]"), OWNERS, "agentops-coordinator"),
    null,
  );
  assert.ok(m.split("\n").every((line) => line.length <= 280));
  // Logins compare case-insensitively; a custom login replaces the default.
  assert.ok(telegramAlert("issue_comment", ev("CGL-Agent-Coordinator[bot]"), OWNERS));
  assert.equal(telegramAlert("issue_comment", ev(), OWNERS, "other-coordinator[bot]"), null);
  assert.ok(telegramAlert("issue_comment", ev("other-coordinator[bot]"), OWNERS, "Other-Coordinator[bot]"));
  // Repositories outside ALLOWED_OWNERS never alert.
  assert.equal(telegramAlert("issue_comment", ev(), "someone-else"), null);
  // An empty field does not swallow the next line.
  const gap = card.replace(/- \*\*CI checks\*\*: .*/, "- **CI checks**:");
  const g = telegramAlert("issue_comment", { ...ev(), comment: { user: { login: "cgl-agent-coordinator[bot]", type: "Bot" }, body: gap } }, OWNERS);
  assert.doesNotMatch(g, /CI: - \*\*AI review/);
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

test("scheduled and dispatchReconcile: runs watchdog then dispatches autoland-reconcile", async () => {
  const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const env = {
    DISPATCH_REPO: "cg/AgentOps",
    COORDINATOR_APP_ID: "1",
    COORDINATOR_PRIVATE_KEY: privateKey.export({ type: "pkcs1", format: "pem" }),
  };
  const calls = [];
  const recentSuccess = new Date(Date.now() - 10 * 60_000).toISOString();
  globalThis.fetch = async (url, init) => {
    calls.push([init.method, url.replace("https://api.github.com", ""), init.body ? JSON.parse(init.body) : null]);
    if (url.endsWith("/installation")) return new Response(JSON.stringify({ id: 9 }), { status: 200 });
    if (url.endsWith("/access_tokens")) return new Response(JSON.stringify({ token: "t" }), { status: 201 });
    if (url.includes("/actions/workflows/autoland.yml/runs")) {
      return new Response(JSON.stringify({ workflow_runs: [{ conclusion: "success", updated_at: recentSuccess }] }), { status: 200 });
    }
    return new Response(null, { status: 204 });
  };
  await worker.scheduled({ cron: "23 */2 * * *" }, env);
  assert.deepEqual(calls[1][2], { repositories: ["AgentOps"], permissions: { actions: "read" } });
  assert.deepEqual(calls[4][2], { repositories: ["AgentOps"], permissions: { contents: "write" } });
  assert.deepEqual(calls[5], [
    "POST",
    "/repos/cg/AgentOps/dispatches",
    { event_type: "autoland-reconcile", client_payload: { source: "router-cron", cron: "23 */2 * * *" } },
  ]);
  assert.equal("repo" in calls[5][2].client_payload, false);
  assert.equal("ref" in calls[5][2].client_payload, false);

  calls.length = 0;
  await dispatchReconcile(env, "", globalThis.fetch);
  assert.deepEqual(calls[2], [
    "POST",
    "/repos/cg/AgentOps/dispatches",
    { event_type: "autoland-reconcile", client_payload: { source: "router-cron" } },
  ]);
});

test("evaluateAutolandWatchdog: alerts on stale Autoland, startup_failure, and failed reconcile", () => {
  const nowMs = Date.parse("2026-12-07T21:23:00Z");
  // Healthy: recent success, no failures
  assert.equal(
    evaluateAutolandWatchdog(
      [{ conclusion: "success", display_title: "autoland", event: "repository_dispatch", updated_at: "2026-12-07T20:10:00Z" }],
      "cg/AgentOps",
      { nowMs, maxStaleMinutes: 150, lookbackMinutes: 130 },
    ),
    null,
  );

  // Stale: last success > 150m ago, startup_failure does NOT count as success
  const staleMsg = evaluateAutolandWatchdog(
    [
      {
        conclusion: "startup_failure",
        display_title: "autoland-reconcile",
        event: "repository_dispatch",
        updated_at: "2026-12-07T19:27:24Z",
        html_url: "https://github.com/cg/AgentOps/actions/runs/47900607596",
      },
      { conclusion: "success", display_title: "autoland", event: "repository_dispatch", updated_at: "2026-12-07T18:30:00Z" },
    ],
    "cg/AgentOps",
    { nowMs, maxStaleMinutes: 150, lookbackMinutes: 130 },
  );
  assert.match(staleMsg, /\[Autoland 告警\] cg\/AgentOps/);
  assert.match(staleMsg, /已 173 分钟无成功运行/);
  assert.match(staleMsg, /startup_failure/);
  assert.match(staleMsg, /47900607596/);

  // startup_failure within lookback still alerts even when another run succeeded recently
  const sfOnlyMsg = evaluateAutolandWatchdog(
    [
      { conclusion: "success", display_title: "autoland", event: "repository_dispatch", updated_at: "2026-12-07T21:10:00Z" },
      {
        conclusion: "startup_failure",
        display_title: "autoland-reconcile",
        event: "repository_dispatch",
        updated_at: "2026-12-07T19:27:24Z",
        html_url: "https://github.com/cg/AgentOps/actions/runs/1",
      },
    ],
    "cg/AgentOps",
    { nowMs, maxStaleMinutes: 150, lookbackMinutes: 130 },
  );
  assert.match(sfOnlyMsg, /startup_failure/);
  assert.doesNotMatch(sfOnlyMsg, /无成功运行/);

  // Empty run list alerts as stale
  const emptyMsg = evaluateAutolandWatchdog([], "cg/AgentOps", { nowMs });
  assert.match(emptyMsg, /近期无成功记录/);
});

test("checkAutolandWatchdog and scheduled: sends Telegram alert on startup_failure or dispatch error", async () => {
  const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const env = {
    DISPATCH_REPO: "cg/AgentOps",
    COORDINATOR_APP_ID: "1",
    COORDINATOR_PRIVATE_KEY: privateKey.export({ type: "pkcs1", format: "pem" }),
    TELEGRAM_BOT_TOKEN: "tok123",
    TELEGRAM_CHAT_ID: "999",
  };
  const tgMessages = [];
  const nowMs = Date.parse("2026-12-07T21:23:00Z");
  globalThis.fetch = async (url, init) => {
    if (url.startsWith("https://api.telegram.org/")) {
      tgMessages.push(JSON.parse(init.body).text);
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    }
    if (url.endsWith("/installation")) return new Response(JSON.stringify({ id: 9 }), { status: 200 });
    if (url.endsWith("/access_tokens")) return new Response(JSON.stringify({ token: "t" }), { status: 201 });
    if (url.includes("/actions/workflows/autoland.yml/runs")) {
      return new Response(
        JSON.stringify({
          workflow_runs: [
            {
              conclusion: "startup_failure",
              display_title: "autoland-reconcile",
              event: "repository_dispatch",
              updated_at: "2026-12-07T19:27:24Z",
              html_url: "https://github.com/cg/AgentOps/actions/runs/47900607596",
            },
          ],
        }),
        { status: 200 },
      );
    }
    return new Response("upstream down", { status: 502 });
  };

  const res = await checkAutolandWatchdog(env, globalThis.fetch, nowMs);
  assert.equal(res.alerted, true);
  assert.match(tgMessages[0], /startup_failure/);

  // scheduled() sends alert on reconcile dispatch failure and still rethrows
  tgMessages.length = 0;
  await assert.rejects(() => worker.scheduled({ cron: "23 */2 * * *" }, env), /502/);
  assert.ok(tgMessages.some((m) => m.includes("Reconcile 定时触发失败")));
});

test("autofixTargets: dispatches only for open non-draft Builder PRs labelled agent:needs-fix", () => {
  const pr = { number: 19, state: "open", draft: false, user: { login: BUILDER } };
  const ev = (overrides = {}) => ({
    action: "labeled",
    label: { name: "agent:needs-fix" },
    repository: repo,
    pull_request: pr,
    ...overrides,
  });
  assert.deepEqual(autofixTargets("pull_request", ev(), BUILDER, OWNERS), [{ repo: "o/r", pr: "19" }]);
  assert.deepEqual(targets("pull_request", ev(), BUILDER, OWNERS), [], "agent:needs-fix label should not re-trigger Autoland");
  assert.deepEqual(autofixTargets("pull_request", ev({ label: { name: "owner-approved" } }), BUILDER, OWNERS), []);
  assert.deepEqual(autofixTargets("pull_request", ev({ action: "unlabeled" }), BUILDER, OWNERS), []);
  assert.deepEqual(autofixTargets("pull_request", ev({ pull_request: { ...pr, draft: true } }), BUILDER, OWNERS), []);
  assert.deepEqual(autofixTargets("pull_request", ev({ pull_request: { ...pr, state: "closed" } }), BUILDER, OWNERS), []);
  assert.deepEqual(autofixTargets("pull_request", ev({ pull_request: { ...pr, user: { login: "someone" } } }), BUILDER, OWNERS), []);
  assert.deepEqual(autofixTargets("pull_request", ev(), BUILDER, "other-owner"), []);
  assert.deepEqual(autofixTargets("pull_request", ev(), "", OWNERS), []);
});

test("fetch: agent:needs-fix label dispatches builder-autofix asynchronously", async () => {
  const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const env = {
    WEBHOOK_SECRET: "s3cret",
    DISPATCH_REPO: "cg/AgentOps",
    COORDINATOR_APP_ID: "1",
    COORDINATOR_PRIVATE_KEY: privateKey.export({ type: "pkcs1", format: "pem" }),
    BUILDER_LOGIN: BUILDER,
    ALLOWED_OWNERS: OWNERS,
  };
  const dispatched = [];
  globalThis.fetch = async (url, init) => {
    if (url.endsWith("/installation")) return new Response(JSON.stringify({ id: 9 }), { status: 200 });
    if (url.endsWith("/access_tokens")) return new Response(JSON.stringify({ token: "t" }), { status: 201 });
    if (url.endsWith("/dispatches")) {
      dispatched.push(JSON.parse(init.body));
      return new Response(null, { status: 204 });
    }
    throw new Error(`unexpected fetch: ${url}`);
  };
  const body = JSON.stringify({
    action: "labeled",
    label: { name: "agent:needs-fix" },
    repository: repo,
    pull_request: { number: 23, state: "open", draft: false, user: { login: BUILDER } },
  });
  const req = new Request("https://router.example/", {
    method: "POST",
    headers: { "x-github-event": "pull_request", "x-hub-signature-256": sign("s3cret", body) },
    body,
  });
  const res = await worker.fetch(req, env);
  assert.equal(res.status, 202);
  assert.deepEqual(dispatched, [{ event_type: "builder-autofix", client_payload: { repo: "o/r", pr: "23" } }]);
});

test("Telegram two-step approval: enforces secret, owner ID, HMAC, TTL, and head_sha match", async () => {
  const headSha = "a".repeat(40);
  const secret = "tg-secret-token";
  const nowSec = 1_750_000_000;
  const env = {
    ALLOWED_OWNERS: OWNERS,
    TELEGRAM_BOT_TOKEN: "bot-tok",
    TELEGRAM_CHAT_ID: "1001",
    TELEGRAM_OWNER_USER_ID: "2002",
    TELEGRAM_WEBHOOK_SECRET: secret,
    TELEGRAM_LOCALE: "zh",
    OWNER_APPROVAL_PAT: "test-pat-value",
  };
  const cardPayload = buildDecisionCardPayload({
    action: "created",
    repository: repo,
    issue: { number: 42, title: "Adjust auth", pull_request: {}, html_url: "https://github.com/o/r/pull/42" },
    comment: {
      user: { login: "cgl-agent-coordinator[bot]", type: "Bot" },
      body: [
        "@boss needs a human: merging this repository deploys; owner approval needed.",
        "",
        "**Owner Decision Card**",
        "- **Independent diff brief**: 更新部署路由过滤规则；仅改路由不影响交易逻辑；单测全绿",
        "- **Sensitive files**: `router/src/index.js`",
        "- **Diff scope**: 1 file(s) (+10/-2)",
        "- **CI checks**: 3 passed, 0 failed",
        "- **AI review**: clean (0 blocking findings)",
        "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges. Rollback via single `git revert` of squash commit.",
        "",
        `<!-- agentops-decision {"deploy":true,"head_sha":"${headSha}","pr":42,"repo":"o/r"} -->`,
      ].join("\n"),
    },
  }, "cgl-agent-coordinator", "zh");
  const kb = await buildInitialKeyboard(cardPayload, secret, nowSec);
  assert.ok(kb.inline_keyboard[0].every((b) => Buffer.byteLength(b.callback_data, "utf8") <= 64));

  const tgCalls = [];
  const ghCalls = [];
  let liveHead = headSha;
  const liveLabels = [{ name: "needs-human" }];
  const fakeFetch = async (url, init) => {
    if (url.startsWith("https://api.telegram.org/")) {
      tgCalls.push([url.split("/").pop(), JSON.parse(init.body)]);
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    }
    if (url.startsWith("https://api.github.com/")) {
      ghCalls.push([init.method, url.replace("https://api.github.com", ""), init.body ? JSON.parse(init.body) : null]);
      if (init.method === "GET") {
        return new Response(JSON.stringify({ state: "open", head: { sha: liveHead }, labels: liveLabels }), { status: 200 });
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    }
    throw new Error(`unexpected url: ${url}`);
  };

  const makeCbReq = (data, { headerSecret = secret, fromId = 2002, chatId = 1001, text = cardPayload.text } = {}) =>
    new Request("https://router.example/telegram", {
      method: "POST",
      headers: { "content-type": "application/json", "x-telegram-bot-api-secret-token": headerSecret },
      body: JSON.stringify({
        callback_query: { id: "cb-1", from: { id: fromId }, data, message: { message_id: 99, chat: { id: chatId }, text } },
      }),
    });

  // Wrong webhook secret -> 401; wrong user ID -> 403.
  assert.equal((await handleTelegramWebhook(makeCbReq(kb.inline_keyboard[0][0].callback_data, { headerSecret: "wrong" }), env, fakeFetch, nowSec)).status, 401);
  assert.equal((await handleTelegramWebhook(makeCbReq(kb.inline_keyboard[0][0].callback_data, { fromId: 9999 }), env, fakeFetch, nowSec)).status, 403);
  assert.equal(ghCalls.length, 0);

  // Step 1: clicking Approve renders confirmation screen with deploy warning and 5-min confirm button (no GitHub write yet).
  tgCalls.length = 0;
  const step1 = await handleTelegramWebhook(makeCbReq(kb.inline_keyboard[0][0].callback_data), env, fakeFetch, nowSec);
  assert.equal(step1.status, 200);
  assert.equal(ghCalls.length, 0);
  const edit1 = tgCalls.find(([m]) => m === "editMessageText")[1];
  assert.match(edit1.text, /二步确认 · 批准并合入 main/);
  assert.match(edit1.text, /高风险提示/);
  const confirmData = edit1.reply_markup.inline_keyboard[0][0].callback_data;
  assert.ok((await verifyCallback(secret, confirmData, "o/r", 42, headSha, nowSec + 60)).ok);
  assert.equal((await verifyCallback(secret, confirmData, "o/r", 42, headSha, nowSec + 301)).error, "expired");

  // Step 2 blocked if head_sha moved before confirmation.
  liveHead = "b".repeat(40);
  tgCalls.length = 0;
  ghCalls.length = 0;
  await handleTelegramWebhook(makeCbReq(confirmData, { text: edit1.text }), env, fakeFetch, nowSec + 10);
  assert.equal(ghCalls.length, 1, "only GET pull request runs; no label added on stale head");
  assert.match(tgCalls.find(([m]) => m === "editMessageText")[1].text, /PR 有新提交/);

  // Step 2 succeeds when head_sha matches: adds owner-approved and removes needs-human.
  liveHead = headSha;
  tgCalls.length = 0;
  ghCalls.length = 0;
  await handleTelegramWebhook(makeCbReq(confirmData, { text: edit1.text }), env, fakeFetch, nowSec + 10);
  assert.deepEqual(ghCalls[1], ["POST", "/repos/o/r/issues/42/labels", { labels: ["owner-approved"] }]);
  assert.deepEqual(ghCalls[2], ["DELETE", "/repos/o/r/issues/42/labels/needs-human", null]);
  assert.match(tgCalls.find(([m]) => m === "editMessageText")[1].text, /已批准 o\/r#42/);

  // Hold acts in one step.
  tgCalls.length = 0;
  ghCalls.length = 0;
  await handleTelegramWebhook(makeCbReq(kb.inline_keyboard[0][1].callback_data), env, fakeFetch, nowSec + 10);
  assert.deepEqual(ghCalls[1], ["POST", "/repos/o/r/issues/42/labels", { labels: ["do-not-merge/hold"] }]);
  assert.match(tgCalls.find(([m]) => m === "editMessageText")[1].text, /已暂缓 o\/r#42/);

  // Close requires two steps and patches PR state=closed.
  const closeConfirm = await signCallback(secret, "C", "o/r", 42, headSha, nowSec + 60);
  tgCalls.length = 0;
  ghCalls.length = 0;
  await handleTelegramWebhook(makeCbReq(closeConfirm, { text: edit1.text }), env, fakeFetch, nowSec + 10);
  assert.deepEqual(ghCalls[1], ["PATCH", "/repos/o/r/pulls/42", { state: "closed" }]);
  assert.match(tgCalls.find(([m]) => m === "editMessageText")[1].text, /已关闭 o\/r#42/);
});

test("non-urgent RED (urgency: daily_digest) suppresses immediate Telegram push; digest card supports per-item SHA-bound buttons", async () => {
  const { signDigestCallback } = await import("../src/index.js");
  const head1 = "a".repeat(40);
  const head2 = "b".repeat(40);
  const digestMeta = JSON.stringify({
    repo: "o/r",
    pr: 10,
    head_sha: head1,
    deploy: false,
    tier: "RED",
    urgency: "daily_digest",
  });
  const suppressed = buildDecisionCardPayload(
    {
      action: "created",
      repository: { full_name: "o/r" },
      issue: { number: 10, title: "Governance config", html_url: "https://github.com/o/r/pull/10", pull_request: {} },
      comment: {
        user: { login: "cgl-agent-coordinator[bot]", type: "Bot" },
        body: `@boss needs a human: changes governance code.\n- **Notification tier**: RED\n- **Action / rollback**: Add \`owner-approved\`.\n<!-- agentops-decision ${digestMeta} -->`,
      },
    },
    "cgl-agent-coordinator[bot]",
    "zh",
    true,
  );
  assert.equal(suppressed, null);

  // Per-item daily digest Telegram card buttons (two-step Approve + head-change refusal + Hold).
  const secret = "tg-digest-secret";
  const nowSec = 1_700_000_000;
  const digestText = [
    "🗓️ [RED 每日汇总] 非紧急待审批 (2 项)",
    "",
    `[1] o/r#10 [head:${head1.slice(0, 12)}] — changes governance code`,
    "https://github.com/o/r/pull/10",
    `[2] o/r#20 [head:${head2.slice(0, 12)}] — changes owner path`,
    "https://github.com/o/r/pull/20",
  ].join("\n");
  const env = {
    TELEGRAM_WEBHOOK_SECRET: secret,
    TELEGRAM_BOT_TOKEN: "bot-tok",
    TELEGRAM_CHAT_ID: "999",
    TELEGRAM_OWNER_USER_ID: "777",
    TELEGRAM_LOCALE: "zh",
    ALLOWED_OWNERS: "o",
    OWNER_APPROVAL_PAT: "pat-owner",
  };
  const tgCalls = [];
  const ghCalls = [];
  let liveHeadFor10 = head1;
  const fakeFetch = async (url, opts) => {
    const u = String(url);
    if (u.startsWith("https://api.telegram.org/")) {
      tgCalls.push([u.split("/").pop(), JSON.parse(opts.body)]);
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    }
    const path = u.replace("https://api.github.com", "");
    ghCalls.push([opts.method || "GET", path, opts.body ? JSON.parse(opts.body) : null]);
    if (path === "/repos/o/r/pulls/10") {
      return new Response(JSON.stringify({ state: "open", head: { sha: liveHeadFor10 }, labels: [{ name: "needs-human" }] }), { status: 200 });
    }
    if (path === "/repos/o/r/pulls/20") {
      return new Response(JSON.stringify({ state: "open", head: { sha: head2 }, labels: [{ name: "needs-human" }] }), { status: 200 });
    }
    return new Response(JSON.stringify({}), { status: 200 });
  };
  const makeCb = (data, text = digestText) =>
    new Request("https://router.example/telegram", {
      method: "POST",
      headers: { "x-telegram-bot-api-secret-token": secret },
      body: JSON.stringify({
        callback_query: { id: "cb-d1", data, from: { id: 777 }, message: { message_id: 55, chat: { id: 999 }, text } },
      }),
    });

  // Step 1 Approve on item [1] -> transitions to 2-step confirmation for o/r#10.
  const cbApprove1 = await signDigestCallback(secret, "a", 1, "o/r", 10, head1, nowSec + 3600);
  await handleTelegramWebhook(makeCb(cbApprove1), env, fakeFetch, nowSec + 5);
  const step2Edit = tgCalls.find(([m]) => m === "editMessageText")[1];
  assert.match(step2Edit.text, /o\/r#10/);
  const confirmBtn = step2Edit.reply_markup.inline_keyboard[0][0].callback_data;
  assert.match(confirmBtn, /^d1:A:1:/);

  // If PR #10 head changed before Step 2 confirm -> refused!
  liveHeadFor10 = "f".repeat(40);
  tgCalls.length = 0;
  ghCalls.length = 0;
  await handleTelegramWebhook(makeCb(confirmBtn, step2Edit.text), env, fakeFetch, nowSec + 10);
  assert.equal(ghCalls.length, 1);
  assert.match(tgCalls.find(([m]) => m === "editMessageText")[1].text, /有新提交.*fffffff/);

  // Hold on item [2] acts directly and leaves item [1] button row intact.
  tgCalls.length = 0;
  ghCalls.length = 0;
  const cbHold2 = await signDigestCallback(secret, "h", 2, "o/r", 20, head2, nowSec + 3600);
  await handleTelegramWebhook(makeCb(cbHold2), env, fakeFetch, nowSec + 15);
  assert.deepEqual(ghCalls[1], ["POST", "/repos/o/r/issues/20/labels", { labels: ["do-not-merge/hold"] }]);
  const holdEdit = tgCalls.find(([m]) => m === "editMessageText")[1];
  assert.match(holdEdit.text, /已暂缓 o\/r#20/);
  assert.equal(holdEdit.reply_markup.inline_keyboard.length, 1);
  assert.match(holdEdit.reply_markup.inline_keyboard[0][0].callback_data, /^d1:a:1:/);

  // Subsequent Cancel on item [1] MUST keep item [2] excluded (cumulative completed set preserved).
  tgCalls.length = 0;
  const cbCancel1 = await signDigestCallback(secret, "x", 1, "o/r", 10, head1, nowSec + 3600);
  await handleTelegramWebhook(makeCb(cbCancel1, holdEdit.text), env, fakeFetch, nowSec + 20);
  const cancelEdit = tgCalls.find(([m]) => m === "editMessageText")[1];
  assert.equal(cancelEdit.reply_markup.inline_keyboard.length, 1);
  assert.match(cancelEdit.reply_markup.inline_keyboard[0][0].callback_data, /^d1:a:1:/);
});
