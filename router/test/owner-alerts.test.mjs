import { readFileSync } from "node:fs";
import test from "node:test";
import assert from "node:assert/strict";
import { createHmac } from "node:crypto";
import worker, { telegramAlert, sendTelegramAlert } from "../src/index.js";

const card = readFileSync(new URL("./fixtures/decision-card.md", import.meta.url), "utf8");
const repository = { full_name: "o/r", id: 12 };
const settings = { TELEGRAM_MODE: "decisions", TELEGRAM_LOCALE: "zh-CN" };
const render = (body, env, login = "cgl-agent-coordinator[bot]") => telegramAlert("issue_comment", {
  repository, action: "created", issue: { number: 1, title: "Update rules", pull_request: {}, html_url: "https://github.com/o/r/pull/1" },
  comment: { user: { login, type: "Bot" }, body },
}, "o", undefined, env);

test("default messages are English, operator may choose Chinese", () => {
  assert.match(render(card), /Your decision/);
  const text = render(card, settings);
  assert.match(text, /待你决定/);
  assert.match(text, /批准后/);
  assert.match(text, /暂不批准/);
  assert.match(text, /查看差异/);
  assert.match(text, /owner-approved/);
});

test("decision mode suppresses noise, incomplete evidence and other senders", () => {
  for (const body of [card.replace("owner\n", "hold\n"), card.replace("aaaaaaaa", "stale"),
    card.replace("0 failed", "1 failed"), card.replace("clean (0 blocking findings)", "exempt / pending"),
    card.replace("0 failed", "0 failed\n- **Decision**: hold")]) {
    assert.equal(render(body, settings), null);
  }
  assert.equal(render(card, settings, "outsider[bot]"), null);
  assert.equal(telegramAlert("repository", { repository, action: "created" }, "o", undefined, settings), null);
  assert.equal(telegramAlert("workflow_run", { repository, action: "completed",
    workflow_run: { event: "schedule", conclusion: "failure" } }, "o", undefined, settings), null);
});

test("watchdog notices cannot leak into the owner-only channel", async () => {
  assert.equal(await sendTelegramAlert({ ...settings, TELEGRAM_BOT_TOKEN: "fixture", TELEGRAM_CHAT_ID: "test" },
    "non-decision", () => assert.fail("unexpected message")), false);
});

test("signed webhook delivers the configured decision without dispatching a merge", async t => {
  const env = { ...settings, ALLOWED_OWNERS: "o", TELEGRAM_BOT_TOKEN: "fixture", TELEGRAM_CHAT_ID: "test", WEBHOOK_SECRET: "test" };
  const messages = [];
  t.mock.method(globalThis, "fetch", async (url, options) => {
    assert.match(url, /telegram[.]org/);
    messages.push(JSON.parse(options.body).text);
    return Response.json({ ok: true });
  });
  for (const content of [card.replace("owner\n", "hold\n"), card]) {
    const body = JSON.stringify({ action: "created", repository, issue: { number: 1, title: "Test",
      pull_request: {}, html_url: "https://github.com/o/r/pull/1" },
      comment: { user: { type: "Bot", login: "cgl-agent-coordinator[bot]" }, body: content } });
    const signature = "sha256=" + createHmac("sha256", env.WEBHOOK_SECRET).update(body).digest("hex");
    const res = await worker.fetch(new Request("https://router.example/", { method: "POST", body,
      headers: { "x-hub-signature-256": signature, "x-github-event": "issue_comment" } }), env);
    assert.equal(res.status, content === card ? 202 : 204);
  }
  assert.equal(messages.length, 1);
  assert.match(messages[0], /待你决定/);
});
