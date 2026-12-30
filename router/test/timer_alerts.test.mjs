import test from "node:test";
import assert from "node:assert/strict";
import { generateKeyPairSync } from "node:crypto";
import { resolveWorkflowRunAlert } from "../src/index.js";

const key = generateKeyPairSync("rsa", { modulusLength: 2048 }).privateKey.export({ type: "pkcs1", format: "pem" });
const env = { ALLOWED_OWNERS: "acme", COORDINATOR_APP_ID: "1", COORDINATOR_PRIVATE_KEY: key, DISPATCH_REPO: "acme/ops" };
const bot = { login: "ci[bot]", type: "Bot" };
const person = { login: "someone", type: "User" };
const run = (id, conclusion, hour, event, actor) => ({
  id, conclusion, event, actor, workflow_id: 7, name: "Guard", path: ".github/workflows/guard.yml", head_branch: "main",
  created_at: `2026-12-28T${hour}:00:00Z`, updated_at: `2026-12-28T${hour}:01:00Z`,
});
const timer = (id, conclusion, hour) => run(id, conclusion, hour, "workflow_dispatch", bot);

function resolve(current, { schedule = [], dispatch = [], down = false, repo = "acme/app", envOverrides = {}, settings = {} }) {
  const fetchImpl = async (url) => {
    if (url.includes("/runs?") && down) return new Response("{}", { status: 502 });
    if (url.includes("/policy-overrides.json")) {
      return settings ? Response.json({ content: btoa(JSON.stringify(settings)) }) : new Response("{}", { status: 502 });
    }
    const body = url.endsWith("/installation") ? { id: 1 }
      : url.endsWith("/access_tokens") ? { token: "t" }
        : { workflow_runs: url.includes("event=schedule") ? schedule : url.includes("event=workflow_dispatch") ? dispatch : [...schedule, ...dispatch] };
    return Response.json(body);
  };
  const payload = { action: "completed", workflow_run: current, repository: { full_name: repo, default_branch: "main" } };
  return resolveWorkflowRunAlert({ ...env, ...envOverrides }, payload, fetchImpl, "en");
}

test("a timer run alerts and recovers like a scheduled run", async () => {
  const schedule = [run(1, "success", "01", "schedule", person)];
  const first = timer(2, "failure", "03");
  const second = timer(3, "failure", "05");
  assert.equal(await resolve(first, { schedule, dispatch: [first] }), null);
  assert.match(await resolve(second, { schedule, dispatch: [second, first] }), /Guard/);
  const cured = timer(4, "success", "07");
  assert.match(await resolve(cured, { schedule, dispatch: [cured, second, first] }), /Guard/);
});

test("a good timer run between two failed scheduled runs prevents the alert", async () => {
  const late = run(3, "failure", "06", "schedule", person);
  const schedule = [late, run(1, "failure", "01", "schedule", person), run(0, "success", "00", "schedule", person)];
  assert.equal(await resolve(late, { schedule, dispatch: [timer(2, "success", "04")] }), null);
  assert.match(await resolve(late, { schedule }), /Guard/);
});

test("manual runs and diagnostics without a schedule stay quiet", async () => {
  const schedule = [run(1, "failure", "01", "schedule", person)];
  const manual = run(2, "failure", "03", "workflow_dispatch", person);
  assert.equal(await resolve(manual, { schedule, dispatch: [manual] }), null);
  const diagnostic = timer(2, "failure", "03");
  assert.equal(await resolve(diagnostic, { dispatch: [diagnostic] }), null);
});

test("a failed timer run alerts when its history cannot be read", async () => {
  assert.match(await resolve(timer(2, "failure", "03"), { down: true }), /Guard/);
});

test("explicitly registered timer-managed workflows alert even with zero schedule history", async () => {
  const autofixFail = {
    ...timer(10, "failure", "03"),
    name: "Builder Autofix",
    path: ".github/workflows/builder-autofix.yml",
  };
  const alert = await resolve(autofixFail, {
    repo: "CodeGovernanceLab/AgentOps",
    envOverrides: { ALLOWED_OWNERS: "CodeGovernanceLab" },
    schedule: [],
    dispatch: [autofixFail],
  });
  assert.match(alert, /Builder Autofix/);

  // Private timer-managed workflows configured via TIMER_WORKFLOWS also alert without schedule history.
  const first = timer(20, "failure", "03");
  const second = timer(21, "failure", "05");
  const prevOk = timer(19, "success", "01");
  const timerEnv = { TIMER_WORKFLOWS: "acme/app:guard.yml" };
  assert.equal(await resolve(first, { schedule: [], dispatch: [first, prevOk], envOverrides: timerEnv }), null);
  assert.match(await resolve(second, { schedule: [], dispatch: [second, first, prevOk], envOverrides: timerEnv }), /Guard/);
  const cured = timer(22, "success", "07");
  assert.match(await resolve(cured, { schedule: [], dispatch: [cured, second, first, prevOk], envOverrides: timerEnv }), /Guard/);
});

test("a timer in the Owner settings makes a workflow a scheduled job", async () => {
  const failure = timer(2, "failure", "03");
  const settings = { "Acme/App": { timers: { "guard.yml": { every_minutes: 60 } } } };
  assert.match(await resolve(failure, { dispatch: [failure], settings }), /Guard/);
  const other = { "acme/app": { timers: { "other.yml": { every_minutes: 60 } } } };
  assert.equal(await resolve(failure, { dispatch: [failure], settings: other }), null);
  assert.match(await resolve(failure, { dispatch: [failure], settings: null }), /Guard/);
});
