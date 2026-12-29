import test from "node:test";
import assert from "node:assert/strict";
import { generateKeyPairSync, createPublicKey, verify, createHmac } from "node:crypto";
import worker, {
  verifySignature,
  targets,
  autofixTargets,
  buildDecisionCardPayload,
  evaluatePatExpiries,
  formatPatExpiryReminder,
  resolveOwnerPat,
  shouldAlertWorkflowRun,
  telegramAlert,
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
  assert.match(enMsg, /❌ Production failure · r/);
  assert.match(enMsg, /Deploy production\n\nReason: Run failed/);
  assert.match(enMsg, /Next step:/);
  const zhMsg = telegramAlert("workflow_run", wf({}), OWNERS, undefined, "", "zh");
  assert.match(zhMsg, /❌ 生产运行告警 · r/);
  assert.match(zhMsg, /Deploy production\n\n原因：运行失败/);
  assert.match(zhMsg, /下一步：/);
  const sfMsg = telegramAlert("workflow_run", wf({ name: "Autoland", event: "repository_dispatch", conclusion: "startup_failure" }), OWNERS, undefined, "", "zh");
  assert.match(sfMsg, /原因：启动失败/);
  // Background best-effort workers and routine ignored workflows stay quiet;
  // unignored default-branch `schedule` workflows fail safe (monitored at threshold 2).
  assert.equal(telegramAlert("workflow_run", wf({ name: "Builder autofix", event: "repository_dispatch" }), OWNERS), null);
  assert.equal(telegramAlert("workflow_run", wf({ name: "Daily digest", event: "schedule" }), OWNERS), null);
  assert.match(telegramAlert("workflow_run", wf({ name: "nightly-sync", event: "schedule" }), OWNERS), /nightly-sync/);
  assert.equal(telegramAlert("workflow_run", wf({ name: "nightly-sync", path: ".github/workflows/nightly-sync.yml", event: "workflow_dispatch" }), OWNERS), null);
  assert.equal(shouldAlertWorkflowRun({ name: "nightly-sync", event: "workflow_dispatch", conclusion: "failure" }, "nightly-sync"), true);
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
  assert.equal(mEn.split("\n").length, 7);
  assert.match(mEn, /🔴 RED · r #12\nRetire monitor\n\nWhat changed: Tightens live risk threshold/);
  assert.match(mEn, /Worst case: touches CODEOWNERS/);
  assert.match(mEn, /Next step: Review and add owner-approved/);
  assert.doesNotMatch(mEn, /Author note: Author explanation here/);
  const m = telegramAlert("issue_comment", ev(), OWNERS, undefined, "", "zh");
  const mLines = m.split("\n");
  assert.equal(mLines.length, 6);
  assert.deepEqual(mLines.slice(0, 3), ["🔴 高风险 · r #12", "Tightens live risk threshold", ""]);
  assert.equal(mLines[3], "最坏情况：touches CODEOWNERS");
  assert.equal(mLines[4], "下一步：请核对后在 GitHub 添加 owner-approved");
  assert.equal(mLines[5], ev().issue.html_url);
  assert.doesNotMatch(m, /📌 干了什么|⚠️ 最大风险|💡 建议|📎 体检|原因：|Head:/);
  const stuck = telegramAlert("issue_comment", ev({ comment: { user: { login: "cgl-agent-coordinator[bot]", type: "Bot" },
    body: "@boss needs a human: no progress (same failure on 3 consecutive pushes).\n\n- **Action / rollback**: Review blockers below and push fix or comment guidance." } }), OWNERS, undefined, "", "zh");
  assert.equal(stuck, null);
  // Other commenters, edits and non-escalation comments are ignored.
  assert.equal(telegramAlert("issue_comment", ev({ comment: { user: { login: "someone", type: "User" }, body: card } }), OWNERS), null);
  assert.equal(telegramAlert("issue_comment", ev({ action: "edited" }), OWNERS), null);
  assert.equal(telegramAlert("issue_comment", ev({ comment: { user: { login: "cgl-agent-coordinator[bot]", type: "Bot" }, body: "**Autoland:** merged" } }), OWNERS), null);
});

test("sendTelegramAlert and fetch: forwards workflow_run failure without failing when unset", async () => {
  assert.equal(await sendTelegramAlert({}, "hello"), false);
  const calls = [];
  globalThis.fetch = async (url, init) => {
    calls.push([url, JSON.parse(init.body)]);
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  };
  const env = { WEBHOOK_SECRET: "w", ALLOWED_OWNERS: OWNERS, TELEGRAM_BOT_TOKEN: "tok123", TELEGRAM_CHAT_ID: "999" };
  // Non-trading single failure without run history is suppressed (transient flake guard).
  const bodyNonTrading = JSON.stringify({
    action: "completed",
    repository: repo,
    workflow_run: { name: "deploy", event: "push", conclusion: "failure", head_branch: "main", html_url: "https://github.com/o/r/actions/runs/2" },
  });
  const reqQuiet = new Request("https://router.example/", { method: "POST", body: bodyNonTrading, headers: { "x-github-event": "workflow_run", "x-hub-signature-256": sign("w", bodyNonTrading) } });
  assert.equal((await worker.fetch(reqQuiet, env)).status, 204);
  assert.equal(calls.length, 0);

  // Trading-path workflow (explicit registry) alerts immediately on 1st failure (fail closed even without history lookup).
  const envQsl = { ...env, ALLOWED_OWNERS: `${OWNERS},QuantStrategyLab` };
  const body = JSON.stringify({
    action: "completed",
    repository: { full_name: "QuantStrategyLab/CharlesSchwabPlatform", default_branch: "main" },
    workflow_run: {
      name: "Execution Report Heartbeat",
      path: ".github/workflows/execution-report-heartbeat.yml",
      event: "schedule",
      conclusion: "failure",
      head_branch: "main",
      html_url: "https://github.com/QuantStrategyLab/CharlesSchwabPlatform/actions/runs/3",
    },
  });
  const req = new Request("https://router.example/", { method: "POST", body, headers: { "x-github-event": "workflow_run", "x-hub-signature-256": sign("w", body) } });
  const res = await worker.fetch(req, envQsl);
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
  const scheduledTime = Date.UTC(2026, 11, 15, 3, 23); // away from the hours with daily checks
  const recentSuccess = new Date(scheduledTime - 10 * 60_000).toISOString();
  globalThis.fetch = async (url, init) => {
    calls.push([init.method, url.replace("https://api.github.com", ""), init.body ? JSON.parse(init.body) : null]);
    if (url.endsWith("/installation")) return new Response(JSON.stringify({ id: 9 }), { status: 200 });
    if (url.endsWith("/access_tokens")) return new Response(JSON.stringify({ token: "t" }), { status: 201 });
    if (url.includes("/actions/workflows/autoland.yml/runs")) {
      return new Response(JSON.stringify({ workflow_runs: [{ conclusion: "success", updated_at: recentSuccess }] }), { status: 200 });
    }
    return new Response(null, { status: 204 });
  };
  await worker.scheduled({ cron: "23 */2 * * *", scheduledTime }, env);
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
  assert.match(staleMsg, /⚠️ 自动合并异常 · AgentOps/);
  assert.match(staleMsg, /已 173 分钟无成功运行/);
  assert.match(staleMsg, /启动失败/);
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
  assert.match(sfOnlyMsg, /启动失败/);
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
  assert.match(tgMessages[0], /启动失败/);

  // scheduled() suppresses a single reconcile dispatch 502 flake and alerts on the 2nd consecutive failure
  tgMessages.length = 0;
  await assert.rejects(() => worker.scheduled({ cron: "23 */2 * * *", scheduledTime: nowMs }, env), /502/);
  assert.equal(tgMessages.some((m) => m.includes("定时补查调度")), false);
  await assert.rejects(() => worker.scheduled({ cron: "23 */2 * * *", scheduledTime: nowMs + 3600_000 }, env), /502/);
  assert.ok(tgMessages.some((m) => m.includes("定时补查调度失败")));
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

test("non-urgent RED (urgency: daily_digest) suppresses immediate Telegram push; urgent RED pushes", () => {
  const head = "a".repeat(40);
  const basePayload = {
    action: "created",
    repository: { full_name: "CodeGovernanceLab/AgentOps" },
    issue: { number: 50, pull_request: {}, html_url: "https://github.com/CodeGovernanceLab/AgentOps/pull/50", title: "Gov config" },
    comment: {
      user: { login: "cgl-agent-coordinator[bot]", type: "Bot" },
      body: [
        "@Pigbibi needs a human: changes governance code `gates/x.py`.",
        "",
        "**Owner Decision Card**",
        "- **Notification tier**: RED",
        "- **Action / rollback**: Add `owner-approved` on GitHub.",
        `<!-- agentops-decision {"repo":"CodeGovernanceLab/AgentOps","pr":50,"head_sha":"${head}","deploy":false,"tier":"RED","urgency":"daily_digest"} -->`,
      ].join("\n"),
    },
  };
  assert.equal(buildDecisionCardPayload(basePayload, "cgl-agent-coordinator", "zh", true), null);

  const urgentPayload = {
    ...basePayload,
    comment: {
      ...basePayload.comment,
      body: basePayload.comment.body.replace('"daily_digest"', '"immediate"'),
    },
  };
  const card = buildDecisionCardPayload(urgentPayload, "cgl-agent-coordinator", "zh", true);
  assert.ok(card && card.tier === "RED" && card.meta?.urgency === "immediate");
});

test("B5 PAT expiry reminder triggers within 7 days and prefers per-org OWNER_APPROVAL_PAT_<ORG>", () => {
  const nowMs = Date.parse("2027-03-08T09:07:00Z");
  const raw = JSON.stringify({
    CodeGovernanceLab: "2027-03-15",
    QuantStrategyLab: "2027-03-16",
    Pigbibi: "2027-03-07",
  });
  const alerts = evaluatePatExpiries(raw, nowMs, 7);
  assert.deepEqual(alerts.map((a) => a.org), ["Pigbibi", "CodeGovernanceLab"]);
  assert.equal(alerts[0].expired, true);
  assert.equal(alerts[1].daysLeft, 7);
  const zhText = formatPatExpiryReminder(alerts, "zh");
  assert.match(formatPatExpiryReminder([alerts[1]], "zh"), /OWNER_APPROVAL_PAT_CODEGOVERNANCELAB$/);
  assert.match(zhText, /剩余 7 天 · 2027-03-15/);
  assert.match(zhText, /wrangler secret put OWNER_APPROVAL_PAT_<ORG>$/);
  assert.match(zhText, /已过期/);
  assert.doesNotMatch(zhText, /QuantStrategyLab/);

  const pat = resolveOwnerPat(
    {
      OWNER_APPROVAL_PAT_CODEGOVERNANCELAB: "direct-cgl",
      OWNER_APPROVAL_PATS: JSON.stringify({ CodeGovernanceLab: "map-cgl" }),
    },
    "CodeGovernanceLab/AgentOps",
  );
  assert.equal(pat, "direct-cgl");
});
