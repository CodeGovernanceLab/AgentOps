import test from "node:test";
import assert from "node:assert/strict";
import { generateKeyPairSync } from "node:crypto";
import worker, {
  isReconcileSlot,
  resolveScheduledTasks,
  shouldAlertWorkflowRun,
  targets,
} from "../src/index.js";

test("issues webhook routes builder ops labels immediately to ops:<number>", () => {
  const base = {
    repository: { full_name: "acme/service" },
    issue: {
      number: 19,
      state: "open",
      user: { login: "agentops-builder[bot]" },
      labels: [{ name: "agentops:run" }],
    },
  };
  assert.deepEqual(
    targets("issues", { ...base, action: "opened" }, "agentops-builder[bot]", "acme"),
    [{ repo: "acme/service", ref: "ops:19" }],
  );
  assert.deepEqual(
    targets("issues", { ...base, action: "labeled", label: { name: "agentops:disable" } }, "agentops-builder[bot]", "acme"),
    [{ repo: "acme/service", ref: "ops:19" }],
  );
  assert.deepEqual(
    targets("issues", { ...base, action: "labeled", label: { name: "agentops:run/guard.yml" } }, "agentops-builder[bot]", "acme"),
    [{ repo: "acme/service", ref: "ops:19" }],
  );
  // Ignore non-ops labels, PRs, closed issues, and untrusted authors.
  assert.deepEqual(
    targets("issues", { ...base, action: "labeled", label: { name: "bug" } }, "agentops-builder[bot]", "acme"),
    [],
  );
  assert.deepEqual(
    targets("issues", { ...base, action: "opened", issue: { ...base.issue, pull_request: {} } }, "agentops-builder[bot]", "acme"),
    [],
  );
  assert.deepEqual(
    targets("issues", { ...base, action: "opened", issue: { ...base.issue, user: { login: "stranger" } } }, "agentops-builder[bot]", "acme"),
    [],
  );
});

test("shouldAlertWorkflowRun covers heartbeat, runtime guard, dead-man, health monitor, and token refresh", () => {
  for (const name of [
    "Execution Report Heartbeat",
    "Runtime Guard",
    "WATCH dead-man checks",
    "Platform Health Monitor",
    "Refresh LongPort Token",
  ]) {
    assert.equal(
      shouldAlertWorkflowRun({ name, conclusion: "failure", event: "schedule" }),
      true,
      `expected alert for ${name}`,
    );
  }
  for (const name of ["Daily Digest", "PR risk gate", "Refresh OpenCode Go Models"]) {
    assert.equal(
      shouldAlertWorkflowRun({ name, conclusion: "failure", event: "schedule" }),
      false,
      `expected no alert for ${name}`,
    );
  }
});

test("resolveScheduledTasks routes 30m health cron and hourly reconcile slots", () => {
  assert.equal(isReconcileSlot(Date.parse("2026-12-14T00:07:00Z")), true);
  assert.equal(isReconcileSlot(Date.parse("2026-12-14T00:37:00Z")), false);
  assert.equal(isReconcileSlot(Date.parse("2026-12-14T01:07:00Z")), true);
  assert.equal(isReconcileSlot(Date.parse("2026-12-14T01:37:00Z")), false);
  assert.equal(isReconcileSlot(Date.parse("2026-12-14T02:07:00Z")), true);
  assert.equal(isReconcileSlot(undefined), false);

  assert.deepEqual(
    resolveScheduledTasks({ cron: "7,37 * * * *", scheduledTime: Date.parse("2026-12-14T00:37:00Z") }),
    { runHealth: true, runReconcile: false },
  );
  assert.deepEqual(
    resolveScheduledTasks({ cron: "7,37 * * * *", scheduledTime: Date.parse("2026-12-14T01:07:00Z") }),
    { runHealth: true, runReconcile: true },
  );
  assert.deepEqual(
    resolveScheduledTasks({ cron: "23 */2 * * *" }),
    { runHealth: false, runReconcile: true },
  );
});

test("status webhook dispatches on R2 agent-approved risk-gate failure and ignores owner-only/pr-template", () => {
  const sha = "a".repeat(40);
  const base = { repository: { full_name: "acme/service", default_branch: "main" }, sha, branches: [{ name: "feat/x" }] };
  assert.deepEqual(
    targets("status", { ...base, state: "failure", context: "risk-gate", description: "R2: needs owner-approved or agent-approved" }, "agentops-builder[bot]", "acme"),
    [{ repo: "acme/service", ref: sha }],
  );
  assert.deepEqual(
    targets("status", { ...base, state: "failure", context: "risk-gate", description: "R3: needs owner-approved" }, "agentops-builder[bot]", "acme"),
    [],
  );
  assert.deepEqual(
    targets("status", { ...base, state: "success", context: "pr-template", description: "PR template sections complete" }, "agentops-builder[bot]", "acme"),
    [],
  );
});

test("scheduled dispatches autoland-health every 30m and isolates failure from hourly reconcile", async () => {
  const { privateKey } = generateKeyPairSync("rsa", { modulusLength: 2048 });
  const env = {
    DISPATCH_REPO: "cg/AgentOps",
    COORDINATOR_APP_ID: "1",
    COORDINATOR_PRIVATE_KEY: privateKey.export({ type: "pkcs1", format: "pem" }),
    TELEGRAM_BOT_TOKEN: "tg-tok",
    TELEGRAM_CHAT_ID: "42",
  };
  const origFetch = globalThis.fetch;
  try {
    const dispatches = [];
    const alerts = [];
    let failHealth = false;
    const recentSuccess = new Date(Date.now() - 10 * 60_000).toISOString();
    globalThis.fetch = async (url, init) => {
      const body = init?.body ? JSON.parse(init.body) : null;
      if (url.startsWith("https://api.telegram.org/")) {
        alerts.push(body?.text || "");
        return new Response(JSON.stringify({ ok: true }), { status: 200 });
      }
      if (url.endsWith("/installation")) return new Response(JSON.stringify({ id: 9 }), { status: 200 });
      if (url.endsWith("/access_tokens")) return new Response(JSON.stringify({ token: "t" }), { status: 201 });
      if (url.includes("/actions/workflows/autoland.yml/runs")) {
        return new Response(JSON.stringify({ workflow_runs: [{ conclusion: "success", updated_at: recentSuccess }] }), { status: 200 });
      }
      if (url.endsWith("/dispatches")) {
        dispatches.push(body);
        if (failHealth && body?.event_type === "autoland-health") {
          return new Response("upstream error", { status: 502 });
        }
        return new Response(null, { status: 204 });
      }
      return new Response(null, { status: 204 });
    };

    // Half-hour tick: only autoland-health runs.
    await worker.scheduled({ cron: "7,37 * * * *", scheduledTime: Date.parse("2026-12-14T00:37:00Z") }, env);
    assert.deepEqual(
      dispatches.map((d) => d.event_type),
      ["autoland-health"],
    );

    // Hourly (:07) tick: both autoland-health and autoland-reconcile run.
    dispatches.length = 0;
    await worker.scheduled({ cron: "7,37 * * * *", scheduledTime: Date.parse("2026-12-14T01:07:00Z") }, env);
    assert.deepEqual(
      dispatches.map((d) => d.event_type),
      ["autoland-health", "autoland-reconcile"],
    );

    // Health dispatch failure alerts Telegram, still runs reconcile, and rethrows.
    dispatches.length = 0;
    alerts.length = 0;
    failHealth = true;
    await assert.rejects(
      () => worker.scheduled({ cron: "7,37 * * * *", scheduledTime: Date.parse("2026-12-14T04:07:00Z") }, env),
      /502/,
    );
    assert.deepEqual(
      dispatches.map((d) => d.event_type),
      ["autoland-health", "autoland-reconcile"],
    );
    assert.equal(alerts.length, 1);
    assert.match(alerts[0], /Health 检查定时触发失败/);
  } finally {
    globalThis.fetch = origFetch;
  }
});
