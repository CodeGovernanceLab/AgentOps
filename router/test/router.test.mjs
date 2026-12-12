import { readFileSync } from "node:fs";
import test from "node:test";
import assert from "node:assert/strict";
import { generateKeyPairSync, createPublicKey, verify, createHmac } from "node:crypto";
import worker, {
  verifySignature,
  targets,
  telegramAlert as renderAlert,
  deliverWorkflowAlert,
  sendTelegramAlert,
  appJwt,
  dispatchAll,
  dispatchReconcile,
  evaluateAutolandWatchdog as renderWatchdog,
  checkAutolandWatchdog,
} from "../src/index.js";

const telegramAlert = (event, payload, owners, login) =>
  renderAlert(event, payload, owners, login, { TELEGRAM_LOCALE: "zh-CN" });
const evaluateAutolandWatchdog = (runs, repo, opts) =>
  renderWatchdog(runs, repo, { ...opts, locale: "zh-CN" });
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

test("telegramAlert: workflow_run failures and Autoland decision cards only", () => {
  const wf = (overrides) => ({
    action: "completed",
    repository: repo,
    workflow_run: { name: "nightly-sync", event: "schedule", conclusion: "failure", head_branch: "main", html_url: "https://github.com/o/r/actions/runs/1", ...overrides },
  });
  const msg = telegramAlert("workflow_run", wf({}), OWNERS);
  assert.match(msg, /Actions 失败 · o\/r/);
  assert.match(msg, /nightly-sync（触发: schedule/);
  assert.match(msg, /你要做:/);
  const sfMsg = telegramAlert("workflow_run", wf({ name: "Autoland", event: "repository_dispatch", conclusion: "startup_failure" }), OWNERS);
  assert.match(sfMsg, /结论: startup_failure/);
  assert.equal(telegramAlert("workflow_run", wf({ conclusion: "success" }), OWNERS), null);
  assert.equal(telegramAlert("workflow_run", wf({ event: "pull_request" }), OWNERS), null);
  assert.equal(telegramAlert("workflow_run", wf({ event: "pull_request_target" }), OWNERS), null);
  assert.equal(telegramAlert("workflow_run", wf({}), "other"), null);
  assert.equal(telegramAlert("workflow_run", wf({ event: "dynamic" }), OWNERS), null);
  const withDefault = (over) => ({ ...wf(over), repository: { ...repo, default_branch: "main" } });
  assert.ok(telegramAlert("workflow_run", withDefault({}), OWNERS));
  assert.ok(telegramAlert("workflow_run", withDefault({ event: "push", head_branch: "release", pull_requests: [] }), OWNERS));
  assert.equal(telegramAlert("workflow_run", withDefault({ event: "push", head_branch: "chore/x", pull_requests: [{ number: 1 }] }), OWNERS), null);

  // The needs-human label alone no longer alerts: the decision card carries the details.
  const labeled = { action: "labeled", label: { name: "needs-human" }, repository: repo,
    pull_request: { number: 12, title: "Update workflow", user: { login: BUILDER }, html_url: "https://github.com/o/r/pull/12" } };
  assert.equal(telegramAlert("pull_request", labeled, OWNERS), null);

  const card = [
    "@boss needs a human: changes owner paths: .github/CODEOWNERS.",
    "",
    "**Owner Decision Card**",
    "- **Diff scope**: 23 file(s) (+10/-6691)",
    "- **CI checks**: 8 passed, 0 failed",
    "- **AI review**: clean (0 blocking findings)",
    "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges. Rollback via single `git revert` of squash commit.",
  ].join("\n");
  const ev = (over = {}) => ({ action: "created", repository: repo,
    issue: { number: 12, title: "Retire monitor", pull_request: {}, html_url: "https://github.com/o/r/pull/12" },
    comment: { user: { login: "cgl-agent-coordinator[bot]", type: "Bot" }, body: card }, ...over });
  const m = telegramAlert("issue_comment", ev(), OWNERS);
  assert.match(m, /需要你处理 · o\/r#12/);
  assert.match(m, /原因　改动了受保护路径/);
  assert.match(m, /规模　23 个文件/);
  assert.match(m, /AI 审查　未发现阻塞问题/);
  assert.match(m, /缺少当前版本的审批依据/);
  assert.match(m, /https:\/\/github.com\/o\/r\/pull\/12$/);
  const stuck = telegramAlert("issue_comment", ev({ comment: { user: { login: "cgl-agent-coordinator[bot]", type: "Bot" },
    body: "@boss needs a human: no progress (same failure on 3 consecutive pushes).\n\n- **Action / rollback**: Review blockers below and push fix or comment guidance." } }), OWNERS);
  assert.match(stuck, /AI 多轮修复没有进展/);
  assert.match(stuck, /先处理阻塞/);
  const unavailable = telegramAlert("issue_comment", ev({ comment: {
    user: { login: "cgl-agent-coordinator[bot]", type: "Bot" },
    body: "@boss needs a human: waiting too long: review service unavailable for this head.",
  } }), OWNERS);
  assert.match(unavailable, /先恢复服务/);
  assert.doesNotMatch(unavailable, /owner-approved|待你决定/);
  // Other commenters, edits and non-escalation comments are ignored.
  assert.equal(telegramAlert("issue_comment", ev({ comment: { user: { login: "someone", type: "User" }, body: card } }), OWNERS), null);
  assert.equal(telegramAlert("issue_comment", ev({ action: "edited" }), OWNERS), null);
  const behind = card.replace("changes owner paths: .github/CODEOWNERS.", "branch is behind base while owner-approved; update branch manually to avoid silently invalidating approval.");
  const manual = ev({ comment: { user: { login: "cgl-agent-coordinator[bot]", type: "Bot" }, body: behind } });
  assert.match(telegramAlert("issue_comment", manual, OWNERS), /手动更新分支/);
  assert.equal(renderAlert("issue_comment", manual, OWNERS, undefined, { TELEGRAM_MODE: "decisions" }), null);
  assert.equal(telegramAlert("issue_comment", ev({ comment: { user: { login: "cgl-agent-coordinator[bot]", type: "Bot" }, body: "**Autoland:** merged" } }), OWNERS), null);
});

test("telegramAlert: parses the card Autoland generates, honors login and owner allowlist", () => {
  const card = readFileSync(new URL("./fixtures/decision-card.md", import.meta.url), "utf8");
  const ev = (login = "cgl-agent-coordinator[bot]", r = repo) => ({ action: "created", repository: r,
    issue: { number: 7, title: "x".repeat(500), pull_request: {}, html_url: "https://github.com/o/r/pull/7" },
    comment: { user: { login, type: "Bot" }, body: card } });
  const m = telegramAlert("issue_comment", ev(), OWNERS);
  assert.match(m, /原因　改动了受保护路径/);
  assert.match(m, /规模　4 个文件 \(\+82\/-15\)/);
  assert.match(m, /检查　1 项通过，0 项失败/);
  assert.match(m, /AI 审查　未发现阻塞问题/);
  assert.match(m, /批准后.*合并/);
  assert.match(m, /暂不批准.*等待/);
  assert.match(m, /核对版本 aaaaaaaaaaaa/);
  assert.doesNotMatch(m, /勾选.*自动合并/);
  assert.ok(m.split("\n").every((line) => line.length <= 220));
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
    TELEGRAM_LOCALE: "zh-CN",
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

test("decision cards keep automation failures out of the approval queue", () => {
  const card = readFileSync(new URL("./fixtures/decision-card.md", import.meta.url), "utf8");
  const render = body => telegramAlert("issue_comment", {
    action: "created", repository: repo, issue: { number: 3, title: "Change settings", pull_request: {} },
    comment: { user: { login: "cgl-agent-coordinator[bot]", type: "Bot" }, body },
  }, OWNERS);
  const hold = render(card.replace("Decision**: owner", "Decision**: hold"));
  assert.match(hold, /先处理阻塞/);
  assert.doesNotMatch(hold, /批准后|勾选/);
  const deploy = render(card.replace("changes owner paths: .github/CODEOWNERS", "merging this repository deploys"));
  assert.match(deploy, /合并.*部署/);
  assert.doesNotMatch(deploy, /单次回滚/);
});

test("repository events are informational and scoped to a known owner and ID", () => {
  const event = { action: "renamed", repository: { ...repo, id: 5 } };
  assert.match(telegramAlert("repository", event, OWNERS), /仓库改名/);
  assert.equal(telegramAlert("repository", event, "other"), null);
  assert.equal(telegramAlert("repository", { ...event, repository: repo }, OWNERS), null);
  assert.equal(telegramAlert("repository", { ...event, action: "edited" }, OWNERS), null);
  assert.deepEqual(targets("repository", event, BUILDER, OWNERS), []);
});

test("deliverWorkflowAlert: first failure pages, repeats do not, success re-arms", async () => {
  const store = new Map();
  const cache = { match: async (k) => store.get(k), put: async (k, v) => { store.set(k, v); }, delete: async (k) => store.delete(k) };
  const send = async () => true;
  const ev = (conclusion, branch = "main") => ({ action: "completed", repository: { full_name: "o/r" },
    workflow_run: { workflow_id: 7, head_branch: branch, conclusion } });
  assert.equal(await deliverWorkflowAlert(ev("failure"), cache, send), true);
  assert.equal(await deliverWorkflowAlert(ev("failure"), cache, send), false);
  assert.equal(await deliverWorkflowAlert(ev("failure", "other"), cache, send), true);
  assert.equal(await deliverWorkflowAlert(ev("success"), cache, send), false);
  assert.equal(await deliverWorkflowAlert(ev("failure"), cache, send), true);
  assert.equal(await deliverWorkflowAlert(ev("failure"), undefined, send), true);
});

test("a failed Telegram delivery does not suppress the next workflow alert", async t => {
  const prior = globalThis.caches;
  const store = new Map();
  globalThis.caches = { default: {
    match: async key => store.get(key),
    put: async (key, value) => store.set(key, value),
    delete: async key => store.delete(key),
  } };
  t.after(() => { if (prior === undefined) delete globalThis.caches; else globalThis.caches = prior; });
  const env = { WEBHOOK_SECRET: "test", ALLOWED_OWNERS: OWNERS, TELEGRAM_BOT_TOKEN: "test", TELEGRAM_CHAT_ID: "test" };
  const body = JSON.stringify({ action: "completed", repository: repo,
    workflow_run: { workflow_id: 1, event: "push", conclusion: "failure", head_branch: "main" } });
  const deliver = () => worker.fetch(new Request("https://router.example/", { method: "POST", body,
    headers: { "x-github-event": "workflow_run", "x-hub-signature-256": sign(env.WEBHOOK_SECRET, body) } }), env);
  let calls = 0;
  t.mock.method(globalThis, "fetch", async () => new Response(null, { status: ++calls === 1 ? 503 : 200 }));
  assert.equal((await deliver()).status, 204);
  assert.equal((await deliver()).status, 202);
  assert.equal((await deliver()).status, 204);
  assert.equal(calls, 2);
});
