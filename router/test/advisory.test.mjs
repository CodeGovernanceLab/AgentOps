import test from "node:test";
import assert from "node:assert/strict";
import { replay, webhook } from "./snapshot.mjs";

const start = Date.parse("2026-01-01T00:00:00Z");
const iso = ms => new Date(ms).toISOString().replace(".000", "");
const minute = 60_000;

function waiting(t) {
  const w = replay(t, 105);
  delete w.env.TELEGRAM_BOT_TOKEN;
  delete w.env.OWNER_APPROVAL_PATS;
  w.now = start;
  t.mock.method(Date, "now", () => w.now);
  const { number, head, base } = w.data.pull;
  w.payload = {
    action: "edited", repository: base.repo, issue: { pull_request: {}, number, state: "open" },
    comment: { ...w.state },
  };
  w.setWait = (sha, since, minutes) => {
    const state = { _head: sha, ai_head: sha, ai_wait_noted: sha, ai_since: iso(since) };
    w.payload.comment.body = "<!-- agentops-state " + JSON.stringify(state) + " -->\n" +
      "**Autoland:** waiting: advisory AI review window (" + minutes + "m max; until " + iso(since + minutes * minute) + ")\n";
  };
  w.setWait(head.sha, start, 30);
  w.emit = () => webhook(w.env, "issue_comment", w.payload);
  w.timer = () => [...w.objects.values()].find(obj => obj.storage.time);
  return w;
}

test("signed Coordinator wait schedules one targeted evaluation at the deadline without a PAT or Telegram", async t => {
  const w = waiting(t);
  await Promise.all([w.emit(), w.emit()]);
  const timer = w.timer();
  assert.equal(timer.storage.time, start + 30 * minute);
  w.now = timer.storage.time - 1;
  await timer.alarm();
  assert.equal(w.dispatches.length, 0);
  w.now++;
  await Promise.all([timer.alarm(), timer.alarm()]);
  await w.emit();
  await timer.alarm();
  assert.equal(w.dispatches.length, 1);
  const { event_type, client_payload } = w.dispatches[0];
  assert.equal(event_type, "autoland");
  assert.ok(client_payload.repo === w.repo && client_payload.ref === String(w.data.pull.number));
  assert.equal(w.writes.length, 0);
});

test("a later head supersedes the old deadline and uses the configured window", async t => {
  const w = waiting(t);
  await w.emit();
  const old = w.payload.comment.body;
  w.now += minute;
  w.setWait("e".repeat(40), w.now, 42);
  await w.emit();
  w.payload.comment.body = old;
  await w.emit();
  assert.equal(w.timer().storage.time, start + 43 * minute);
  w.now = start + 30 * minute;
  await w.timer().alarm();
  assert.equal(w.dispatches.length, 0);
  w.now = start + 43 * minute;
  await w.timer().alarm();
  assert.equal(w.dispatches.length, 1);
});

test("untrusted, non-waiting, stale and unallowlisted notifications never dispatch", async t => {
  const w = waiting(t);
  const trusted = w.payload.comment.user;
  w.payload.comment.user = { ...trusted, type: "User" };
  await w.emit();
  w.payload.comment.user = trusted;
  const body = w.payload.comment.body;
  w.payload.comment.body = body.replace("waiting:", "evaluating:");
  await w.emit();
  w.payload.comment.body = body.replace("ai_wait_noted", "old_wait");
  await w.emit();
  w.payload.comment.body = body;
  w.now += 2 * 86400000;
  await w.emit();
  assert.equal(w.timer(), undefined);
  w.now = start;
  await w.emit();
  w.env.ALLOWED_OWNERS = "";
  w.now = w.timer().storage.time;
  await w.timer().alarm();
  assert.equal(w.dispatches.length, 0);
});

test("dispatch retries are bounded even with redelivery", async t => {
  const w = waiting(t);
  w.dispatchStatus = 503;
  await w.emit();
  const timer = w.timer();
  for (let i = 0; i < 5; i++) {
    w.now = timer.storage.time;
    await timer.alarm();
    await w.emit();
  }
  assert.equal(w.dispatches.length, 3);
});

test("extending the deadline for the same head and window rearms the alarm", async t => {
  const w = waiting(t);
  const { head } = w.data.pull;
  w.setWait(head.sha, start, 5);
  await w.emit();
  const timer = w.timer();
  assert.equal(timer.storage.time, start + 5 * minute);
  w.now = start + 5 * minute;
  await timer.alarm();
  assert.equal(w.dispatches.length, 1);

  // Reviewer started running and Autoland extended the same window from 5m to 30m.
  w.setWait(head.sha, start, 30);
  await w.emit();
  assert.equal(timer.storage.time, start + 30 * minute);
  w.now = start + 30 * minute;
  await timer.alarm();
  assert.equal(w.dispatches.length, 2);

  // Replaying the same 30m deadline does not rearm once completed.
  await w.emit();
  await timer.alarm();
  assert.equal(w.dispatches.length, 2);
});
