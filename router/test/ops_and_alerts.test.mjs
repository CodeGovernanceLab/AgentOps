import test from "node:test";
import assert from "node:assert/strict";
import { generateKeyPairSync } from "node:crypto";
import worker, {
  evaluateRuntimeWorkflowSignal,
  isReconcileSlot,
  isTradingPathWorkflow,
  resetRuntimeAlertState,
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
  for (const name of [
    "Daily Digest",
    "PR risk gate",
    "Refresh OpenCode Go Models",
    "CodeQL",
    "Docs Check",
    "CI Tests",
    "Dependabot Updates",
    "Live Read-Only UI Audit",
    "Production Docs Check",
  ]) {
    assert.equal(
      shouldAlertWorkflowRun({ name, conclusion: "failure", event: "schedule", head_branch: "main" }, "", "main"),
      false,
      `expected no alert for ${name}`,
    );
  }
  for (const ev of ["pull_request", "pull_request_target", "dynamic", "dependabot", "merge_group"]) {
    assert.equal(
      shouldAlertWorkflowRun({ name: "Deploy production", conclusion: "failure", event: ev, head_branch: "main" }, "", "main"),
      false,
      `expected ignored event ${ev}`,
    );
  }
  assert.equal(
    shouldAlertWorkflowRun({ name: "Deploy production", conclusion: "failure", event: "push", head_branch: "feat/x" }, "", "main"),
    false,
    "non-default branch must never page ops alerts",
  );
});

test("evaluateRuntimeWorkflowSignal enforces 2-failure threshold (1 for trading), per-day dedupe, and one recovery notice", () => {
  // 1) Non-trading production runtime job (threshold = 2):
  const mk = (id, conclusion, ts, name = "Runtime Guard") => ({ id, name, conclusion, event: "schedule", updated_at: ts });
  const r1 = mk(1, "failure", "2026-12-14T10:00:00Z");
  const r2 = mk(2, "failure", "2026-12-14T10:30:00Z");
  const r3 = mk(3, "failure", "2026-12-14T11:00:00Z");
  const r4 = mk(4, "failure", "2026-12-15T00:30:00Z");
  const r5 = mk(5, "success", "2026-12-15T01:00:00Z");
  const r6 = mk(6, "success", "2026-12-15T01:30:00Z");
  const ok0 = mk(0, "success", "2026-12-14T09:30:00Z");

  assert.equal(isTradingPathWorkflow("QuantStrategyLab/QuantRuntimeSettings", "Runtime Guard"), false);
  // Single transient failure -> suppressed.
  assert.equal(evaluateRuntimeWorkflowSignal([ok0], r1, { repo: "QuantStrategyLab/QuantRuntimeSettings" }).action, "suppress");
  // 2nd consecutive failure -> alerts.
  const d2 = evaluateRuntimeWorkflowSignal([r1, ok0], r2, { repo: "QuantStrategyLab/QuantRuntimeSettings" });
  assert.equal(d2.action, "alert");
  assert.equal(d2.consecutiveFailures, 2);
  // 3rd failure on same UTC day -> deduped.
  assert.equal(evaluateRuntimeWorkflowSignal([r2, r1, ok0], r3, { repo: "QuantStrategyLab/QuantRuntimeSettings" }).reason, "deduped_today");
  // Failure on next UTC day -> alerts once again.
  assert.equal(evaluateRuntimeWorkflowSignal([r3, r2, r1, ok0], r4, { repo: "QuantStrategyLab/QuantRuntimeSettings" }).action, "alert");
  // First success after alerted streak -> ONE recovery notice.
  const rec = evaluateRuntimeWorkflowSignal([r4, r3, r2, r1, ok0], r5, { repo: "QuantStrategyLab/QuantRuntimeSettings" });
  assert.equal(rec.action, "recover");
  assert.equal(rec.priorFailures, 4);
  // Subsequent success -> silent.
  assert.equal(evaluateRuntimeWorkflowSignal([r5, r4, r3, r2, r1], r6, { repo: "QuantStrategyLab/QuantRuntimeSettings" }).action, "suppress");

  // 2) Trading-path job (explicit registry, threshold = 1): alerts on 1st failure, dedupes same day, recovers once.
  const mkTrading = (id, conclusion, ts) => ({
    id,
    name: "Execution Report Heartbeat",
    path: ".github/workflows/execution-report-heartbeat.yml",
    conclusion,
    event: "schedule",
    updated_at: ts,
  });
  const t1 = mkTrading(11, "failure", "2026-12-14T14:30:00Z");
  const t2 = mkTrading(12, "failure", "2026-12-14T17:30:00Z");
  const t3 = mkTrading(13, "success", "2026-12-14T18:00:00Z");
  assert.equal(isTradingPathWorkflow("QuantStrategyLab/InteractiveBrokersPlatform", ".github/workflows/execution-report-heartbeat.yml"), true);
  assert.equal(evaluateRuntimeWorkflowSignal([], t1, { repo: "QuantStrategyLab/InteractiveBrokersPlatform" }).action, "alert");
  assert.equal(evaluateRuntimeWorkflowSignal([t1], t2, { repo: "QuantStrategyLab/InteractiveBrokersPlatform" }).reason, "deduped_today");
  assert.equal(evaluateRuntimeWorkflowSignal([t2, t1], t3, { repo: "QuantStrategyLab/InteractiveBrokersPlatform" }).action, "recover");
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
      if (url.endsWith("/autoland/policy-overrides.json")) return Response.json({ content: btoa("{}") });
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

    // Single transient health dispatch 502 is suppressed; 2nd consecutive failure alerts once/day; recovery notifies once.
    resetRuntimeAlertState();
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
    assert.equal(alerts.length, 0, "single transient health dispatch failure must not alert");

    await assert.rejects(
      () => worker.scheduled({ cron: "7,37 * * * *", scheduledTime: Date.parse("2026-12-14T04:37:00Z") }, env),
      /502/,
    );
    assert.equal(alerts.length, 1);
    assert.match(alerts[0], /健康检查调度失败 · AgentOps\n\n次数：连续失败 2 次\n原因：GitHub HTTP 502/);

    // 3rd failure same UTC day is deduped.
    await assert.rejects(
      () => worker.scheduled({ cron: "7,37 * * * *", scheduledTime: Date.parse("2026-12-14T05:07:00Z") }, env),
      /502/,
    );
    assert.equal(alerts.length, 1);

    // Recovery sends one recovery notice, then stays silent.
    failHealth = false;
    await worker.scheduled({ cron: "7,37 * * * *", scheduledTime: Date.parse("2026-12-14T05:37:00Z") }, env);
    assert.equal(alerts.length, 2);
    assert.match(alerts[1], /已恢复/);
    await worker.scheduled({ cron: "7,37 * * * *", scheduledTime: Date.parse("2026-12-14T06:07:00Z") }, env);
    assert.equal(alerts.length, 2);
  } finally {
    resetRuntimeAlertState();
    globalThis.fetch = origFetch;
  }
});
