import test from "node:test";
import assert from "node:assert/strict";
import worker from "../src/index.js";
import { replay } from "./snapshot.mjs";

function oneCard(w, action) {
  const sent = w.telegram.filter(m => m.method === "sendMessage");
  assert.equal(sent.length, 1);
  const button = sent[0].reply_markup.inline_keyboard[0][0];
  assert.equal(button.text, action);
  assert.match(button.callback_data, /^p1:/);
  assert.equal(w.writes.length, 0);
  return button;
}

test("labeled webhook delivers exactly one renewal across concurrent and repeated events", async t => {
  const w = replay(t, 105);
  await Promise.all([w.label(), w.label()]);
  await w.label();
  assert.equal(w.dispatches.length, 3);
  oneCard(w, "✅ 重新批准");
});

test("labeled webhook with the configured App ID but no optional login still sees Coordinator evidence", async t => {
  const w = replay(t, 105);
  delete w.env.COORDINATOR_LOGIN;
  await w.label();
  oneCard(w, "✅ 重新批准");
});

function tap(w, button) {
  return worker.fetch(new Request("https://router.example/telegram", {
    method: "POST", headers: { "x-telegram-bot-api-secret-token": w.env.TELEGRAM_WEBHOOK_SECRET },
    body: JSON.stringify({ callback_query: {
      id: "action", from: { id: 2 }, data: button.callback_data, message: { message_id: 1, chat: { id: 1 } },
    } }),
  }), w.env);
}

for (const n of [322, 1107]) {
  test("outdated approval uses the current branch tip for " + n, async t => {
    const w = replay(t, n);
    w.data.files = [{ filename: "src/app.js" }];
    assert.equal(w.data.compare.behind_by, 0);
    await w.label();
    assert.equal(w.liveComparisons, 1);
    const button = oneCard(w, "🔄 更新分支");
    await Promise.all([tap(w, button), tap(w, button)]);
    assert.equal(w.liveComparisons, 2);
    assert.equal(w.writes.length, 1);
    const [method, path, body] = w.writes[0];
    assert.equal(method, "PUT");
    assert.equal(path, "pulls/" + n + "/update-branch");
    assert.ok(body.expected_head_sha === w.data.pull.head.sha);
  });
}

for (const [name, files, locale, action, link, diff] of [
  ["workflow change", [{ filename: "README.md" }, { filename: ".github/workflows/x.yml" }], "zh",
    "下一步：在 GitHub 点 Update branch", "在 GitHub 更新分支", "查看差异"],
  ["unavailable file list", null, "en",
    "Next step: Use Update branch on GitHub", "Update on GitHub", "View diff"],
]) {
  test("update links to GitHub for " + name, async t => {
    const w = replay(t, 1107);
    w.env.TELEGRAM_LOCALE = locale;
    w.data.files = files;
    await w.label();
    assert.equal(w.telegram.length, 1);
    const msg = w.telegram[0];
    const url = `https://github.com/${w.repo}/pull/1107`;
    assert.equal(msg.text.split("\n").at(-1), action);
    assert.deepEqual(msg.reply_markup.inline_keyboard.flat(), [{ text: link, url }, { text: diff, url: url + "/files" }]);
    assert.deepEqual(w.writes, []);
  });
}

test("a changed workflow flag suppresses duplicate delivery and stops the original callback", async t => {
  const w = replay(t, 322);
  w.data.files = [];
  await w.label();
  const button = oneCard(w, "🔄 更新分支");
  w.data.files = [{ filename: ".github/workflows/x.yml" }];
  await w.label();
  oneCard(w, "🔄 更新分支");
  await tap(w, button);
  assert.deepEqual(w.writes, []);
  assert.match(w.telegram.find(m => m.method === "editMessageText").text, /已停止/);
});

test("a second base advance invalidates the original update button", async t => {
  const w = replay(t, 322);
  w.data.files = [];
  await w.label();
  const button = oneCard(w, "🔄 更新分支");
  w.data.branch.commit.sha = "f".repeat(40);
  await tap(w, button);
  assert.equal(w.liveComparisons, 2);
  assert.equal(w.writes.length, 0);
});

test("a pre-label renewal with unchanged CI cannot suppress a usable renewal", async t => {
  const w = replay(t, 105);
  const pr = w.data.pull;
  pr.labels = pr.labels.filter(l => l.name !== "documentation");
  await w.label("needs-human");
  const first = oneCard(w, "✅ 重新批准");
  w.telegram.length = 0;
  pr.labels.push({ name: "documentation" });
  await w.label();
  await w.label();
  const second = oneCard(w, "✅ 重新批准");
  assert.notEqual(first.callback_data, second.callback_data);
});

for (const [name, change] of Object.entries({
  "wrong Coordinator App": w => { delete w.env.COORDINATOR_LOGIN; w.env.COORDINATOR_APP_ID = "0"; },
  "wrong explicit login": w => { w.env.COORDINATOR_LOGIN = "another"; },
  "only a similarly named PAT": w => {
    const owner = w.repo.split("/")[0];
    w.env.OWNER_APPROVAL_PATS = JSON.stringify({ [owner + "GovOps"]: "other-test" });
  },
  "not allowlisted": w => { w.env.ALLOWED_OWNERS = "other"; },
})) {
  test("renewal fails closed with " + name, async t => {
    const w = replay(t, 105);
    change(w);
    await w.label();
    assert.equal(w.telegram.length, 0);
    assert.equal(w.writes.length, 0);
  });
}

for (const [name, change] of Object.entries({
  "wrong branch": w => { w.data.branch.name = "release"; },
  "invalid tip": w => { w.data.branch.commit.sha = "main"; },
  "failed tests": w => { w.data["check-runs"].check_runs.find(r => r.name === "test").conclusion = "failure"; },
  "wrong approval actor": w => { w.env.OWNER_LOGIN = "other"; },
})) {
  test("no update on " + name, async t => {
    const w = replay(t, 1107);
    change(w);
    await w.label();
    assert.equal(w.telegram.length, 0);
    assert.equal(w.writes.length, 0);
  });
}

// The base branch moved on, but nothing says that this branch must be updated. The Owner can
// still renew the approval: it only writes the label, and all merge checks follow after it.
for (const [name, change] of Object.entries({
  "no commits behind": w => { w.behind = 0; },
  "required cancelled job": w => {
    w.data.branch.protection = { required_status_checks: { contexts: ["Evaluate PR governance"] } };
  },
  "untrusted gate": w => { w.data.statuses[0].creator.login = "other"; },
})) {
  test("renewal instead of an update on " + name, async t => {
    const w = replay(t, 1107);
    change(w);
    await w.label();
    oneCard(w, "✅ 重新批准");
    assert.equal(w.writes.length, 0);
  });
}

test("owner_notify_skip logs structured reason for deduped and no_action", async t => {
  const logs = [];
  const orig = console.info;
  console.info = (...args) => logs.push(args.join(" "));
  t.after(() => { console.info = orig; });

  const w = replay(t, 105);
  await w.label("needs-human");
  await w.label("needs-human");
  assert.ok(logs.some(line => line.includes("owner_notify_skip") && line.includes("reason=deduped")));

  logs.length = 0;
  const w2 = replay(t, 1107);
  w2.data.branch.name = "release";
  await w2.label();
  assert.ok(logs.some(line => line.includes("owner_notify_skip") && line.includes("reason=no_action")));
});
