// A ruleset can pin required checks to GitHub Actions. Commit statuses name a creator but no app.
import test from "node:test";
import assert from "node:assert/strict";
import { replay } from "./snapshot.mjs";

const ACTIONS = { type: "Bot", login: "github-actions[bot]" };
const pin = context => ({ context, integration_id: 15368 });

function pinned(t, creator) {
  const w = replay(t, 105); // approval on an older head, live base unchanged
  const status = (id, context, state, description) => ({ id, context, state, description, creator });
  w.data["check-runs"].check_runs[0].app = { id: 15368, slug: "github-actions" };
  w.data.statuses = [
    status(4, "risk-gate", "failure", "R2: needs owner-approved or agent-approved"),
    status(5, "ai-review", "success", "no receipt (advisory)"),
  ];
  w.data.rules = [{ type: "required_status_checks",
    parameters: { required_status_checks: ["test", "risk-gate", "ai-review"].map(pin) } }];
  return w;
}

test("a status from GitHub Actions satisfies its pin, so a stale approval gets one renewal card", async t => {
  const w = pinned(t, ACTIONS);
  await w.label();
  await w.label();
  assert.equal(w.telegram.length, 1);
  assert.equal(w.telegram[0].reply_markup.inline_keyboard[0][0].text, "✅ 重新批准");
  assert.deepEqual(w.writes, []);
});

for (const [name, creator] of [
  ["a user with the same login", { ...ACTIONS, type: "User" }],
  ["another bot", { type: "Bot", login: "other[bot]" }],
  ["no creator", undefined],
]) {
  test("a status from " + name + " does not satisfy the pin", async t => {
    const w = pinned(t, creator);
    await w.label();
    assert.equal(w.telegram.length, 0);
  });
}
