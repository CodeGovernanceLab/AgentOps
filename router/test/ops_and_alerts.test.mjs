import test from "node:test";
import assert from "node:assert/strict";
import { shouldAlertWorkflowRun, targets } from "../src/index.js";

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
