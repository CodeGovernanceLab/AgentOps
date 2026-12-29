import test from "node:test";
import assert from "node:assert/strict";
import { flushToggles, queueToggle, toggleReceipt, toggleSummary } from "../src/toggles.js";

const env = { BUILDER_LOGIN: "builder[bot]", COORDINATOR_LOGIN: "coordinator" };
function event(id, op, note = "per Owner decision") {
  const receipt = JSON.stringify({ note, toggles: [[op, "test.yml"]] });
  return { action: "created", repository: { full_name: "org/app" },
    issue: { number: id, user: { login: "builder[bot]", type: "Bot" } },
    comment: { id, user: { login: "coordinator[bot]", type: "Bot" },
      body: "Autoland:\nresult\n<!-- agentops-ops " + receipt + " -->" } };
}

test("only Coordinator receipts for noted Builder ops enter the informational queue", () => {
  const p = event(1, "disable");
  assert.ok(toggleReceipt(p, env));
  assert.equal(toggleReceipt(event(1, "disable", "  "), env), null);
  assert.equal(toggleReceipt({ ...p, action: "edited" }, env), null);
  assert.equal(toggleReceipt(p, { ...env, BUILDER_LOGIN: "another[bot]" }), null);
  assert.equal(toggleReceipt(p, { ...env, COORDINATOR_LOGIN: "another" }), null);
  p.issue.user.type = "User";
  assert.equal(toggleReceipt(p, env), null);
});

test("ten disables, one enable and a redelivery share one durable ten-minute window", async () => {
  const map = new Map(), sent = [];
  let alarm;
  const storage = {
    get: k => map.get(k), put: (k, v) => map.set(k, v), list: () => map, delete: k => map.delete(k),
    setAlarm: t => { alarm = t; }, getAlarm: () => alarm,
  };
  const send = entries => sent.push(toggleSummary(entries, false));
  for (let id = 1; id <= 10; id++) await queueToggle(storage, toggleReceipt(event(id, "disable"), env), 100 * id);
  await queueToggle(storage, toggleReceipt(event(1, "disable"), env), 40000);
  await queueToggle(storage, toggleReceipt(event(11, "enable"), env), 599999);
  await queueToggle(storage, toggleReceipt(event(12, "enable"), env), 600000);
  assert.equal(alarm, 600000);
  alarm = null; // the platform clears an alarm when it goes off
  await flushToggles(storage, 600001, send);
  assert.equal(sent.length, 1);
  assert.match(sent[0], /Disabled: 10\nEnabled: 1\n· app #1\n/);
  assert.equal(sent[0].match(/^· /gm).length, 8);
  assert.match(sent[0], /\+3 more\nReason: per Owner decision$/);
  assert.doesNotMatch(sent[0], /⚠/);
  assert.equal(alarm, 1200000);
  await flushToggles(storage, 1200000, send);
  assert.equal(sent.length, 2);
  assert.doesNotMatch(sent[1], /Disabled/);
});
