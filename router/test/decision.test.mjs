import test from "node:test";
import assert from "node:assert/strict";
import { readFileSync } from "node:fs";
import { prChange, withStatus } from "../src/pr_state.js";
import { decisionCard } from "../src/telegram.js";
import { buildDecisionCardPayload, buildInitialKeyboard, handleTelegramWebhook, signCallback, telegramAlert, verifyCallback } from "../src/index.js";

const OWNERS = "o";
const repo = { full_name: "o/r", default_branch: "main" };

test("a closed PR answers on first tap and confirmation with no GitHub write", async () => {
  const secret = "test";
  const env = { TELEGRAM_BOT_TOKEN: "bot", TELEGRAM_WEBHOOK_SECRET: secret, TELEGRAM_OWNER_USER_ID: "2",
    TELEGRAM_CHAT_ID: "1", OWNER_APPROVAL_PAT: "test", ALLOWED_OWNERS: OWNERS };
  for (const [state, expected] of [
    [{ merged: true }, "✅ Merged, nothing to do"],
    [{ merged_at: "2026-01-02" }, "✅ Merged, nothing to do"],
    [{ state_reason: "not_planned" }, "Closed: not planned"],
    [{}, "Closed: without merging"],
  ]) {
    for (const op of ["a", "A", "h", "c", "C"]) {
      const calls = [];
      const fake = async (url, init) => {
        if (url.startsWith("https://api.github.com")) {
          assert.equal(init.method, "GET");
          return Response.json({ state: "closed", ...state });
        }
        calls.push([url.split("/").pop(), JSON.parse(init.body)]);
        return Response.json({ ok: true });
      };
      const data = await signCallback(secret, op, "o/r", 3, "b".repeat(40), 101);
      const request = new Request("https://router.example/telegram", {
        method: "POST", headers: { "x-telegram-bot-api-secret-token": secret },
        body: JSON.stringify({ callback_query: { id: "abc", from: { id: 2 }, data,
          message: { chat: { id: 1 }, message_id: 42, text: "🔴 [RED] · o/r#3 · Change\nRisk\nAction" } } }),
      });
      await handleTelegramWebhook(request, env, fake, 100);
      assert.equal(calls[0][0], "answerCallbackQuery");
      assert.equal(calls[0][1].text, expected);
      assert.equal(calls[1][1].message_id, 42);
      assert.deepEqual(calls[1][1].reply_markup.inline_keyboard, []);
    }
  }
});

test("telegramAlert: parses the card Autoland generates, honors login and owner allowlist", () => {
  const card = readFileSync(new URL("./fixtures/decision-card.md", import.meta.url), "utf8");
  const ev = (login = "cgl-agent-coordinator[bot]", r = repo) => ({ action: "created", repository: r,
    issue: { number: 7, title: "x".repeat(500), pull_request: {}, html_url: "https://github.com/o/r/pull/7" },
    comment: { user: { login, type: "Bot" }, body: card } });
  const m = telegramAlert("issue_comment", ev(), OWNERS, undefined, "", "zh");
  assert.match(m, /^🔴 RED · r #7/m);
  assert.match(m, /^最坏情况：错误的规则可能放行未经审批的改动/m);
  assert.equal(m.split("\n").length, 6);
  assert.equal(m.split("\n")[1], "x".repeat(67) + "...");
  assert.doesNotMatch(m, /📌 干了什么|⚠️ 最大风险|💡 建议|📎 体检|👉 操作：/);
  assert.match(
    telegramAlert("issue_comment", ev("agentops-coordinator[bot]"), OWNERS, "agentops-coordinator", "", "zh"),
    /· r #7/,
    "COORDINATOR_LOGIN without [bot] matches GitHub bot login",
  );
  assert.match(
    telegramAlert("issue_comment", ev("agentops-coordinator[bot]"), OWNERS, "agentops-coordinator[bot]", "", "en"),
    /· r #7/,
    "COORDINATOR_LOGIN with [bot] matches GitHub bot login",
  );
  assert.equal(
    telegramAlert("issue_comment", ev("other-bot[bot]"), OWNERS, "agentops-coordinator"),
    null,
  );
  assert.ok(m.split("\n").every((line) => line.length <= 280));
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

async function approvalFixture() {
  const headSha = "a".repeat(40);
  const secret = "tg-secret-token";
  const nowSec = 1_750_000_000;
  const env = {
    ALLOWED_OWNERS: OWNERS,
    TELEGRAM_BOT_TOKEN: "bot-tok",
    TELEGRAM_CHAT_ID: "1001",
    TELEGRAM_OWNER_USER_ID: "2002",
    TELEGRAM_WEBHOOK_SECRET: secret,
    TELEGRAM_LOCALE: "zh",
    OWNER_APPROVAL_PAT: "test-pat-value",
  };
  const cardPayload = buildDecisionCardPayload({
    action: "created",
    repository: repo,
    issue: { number: 42, title: "Adjust auth", pull_request: {}, html_url: "https://github.com/o/r/pull/42" },
    comment: {
      user: { login: "cgl-agent-coordinator[bot]", type: "Bot" },
      body: [
        "@boss needs a human: merging this repository deploys; owner approval needed.",
        "",
        "**Owner Decision Card**",
        "- **Independent diff brief**: 更新部署路由过滤规则；仅改路由不影响交易逻辑；单测全绿",
        "- **Sensitive files**: `router/src/index.js`",
        "- **Diff scope**: 1 file(s) (+10/-2)",
        "- **CI checks**: 3 passed, 0 failed",
        "- **AI review**: clean (0 blocking findings)",
        "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges. Rollback via single `git revert` of squash commit.",
        "",
        `<!-- agentops-decision {"deploy":true,"head_sha":"${headSha}","pr":42,"repo":"o/r"} -->`,
      ].join("\n"),
    },
  }, "cgl-agent-coordinator", "zh", true);
  const kb = await buildInitialKeyboard(cardPayload, secret, nowSec);
  assert.ok(kb.inline_keyboard[0].every((b) => Buffer.byteLength(b.callback_data, "utf8") <= 64));

  const tgCalls = [];
  const ghCalls = [];
  let liveHead = headSha;
  const liveLabels = [{ name: "needs-human" }];
  const fakeFetch = async (url, init) => {
    if (url.startsWith("https://api.telegram.org/")) {
      tgCalls.push([url.split("/").pop(), JSON.parse(init.body)]);
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    }
    if (url.startsWith("https://api.github.com/")) {
      ghCalls.push([init.method, url.replace("https://api.github.com", ""), init.body ? JSON.parse(init.body) : null]);
      if (init.method === "GET") {
        return new Response(JSON.stringify({ state: "open", head: { sha: liveHead }, labels: liveLabels }), { status: 200 });
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    }
    throw new Error(`unexpected url: ${url}`);
  };

  const makeCbReq = (data, { headerSecret = secret, fromId = 2002, chatId = 1001, text = cardPayload.text } = {}) =>
    new Request("https://router.example/telegram", {
      method: "POST",
      headers: { "content-type": "application/json", "x-telegram-bot-api-secret-token": headerSecret },
      body: JSON.stringify({
        callback_query: { id: "cb-1", from: { id: fromId }, data, message: { message_id: 99, chat: { id: chatId }, text, reply_markup: kb } },
      }),
    });

  return { headSha, secret, nowSec, env, kb, tgCalls, ghCalls, makeCbReq, fakeFetch, setHead: sha => { liveHead = sha; } };
}

test("Telegram two-step approval: enforces secret, owner ID, HMAC, TTL, and head_sha match", async () => {
  const { headSha, secret, nowSec, env, kb, tgCalls, ghCalls, makeCbReq, fakeFetch, setHead } = await approvalFixture();
  // Wrong webhook secret -> 401; wrong user ID -> 403.
  assert.equal((await handleTelegramWebhook(makeCbReq(kb.inline_keyboard[0][0].callback_data, { headerSecret: "wrong" }), env, fakeFetch, nowSec)).status, 401);
  assert.equal((await handleTelegramWebhook(makeCbReq(kb.inline_keyboard[0][0].callback_data, { fromId: 9999 }), env, fakeFetch, nowSec)).status, 403);
  assert.equal(ghCalls.length, 0);

  // Step 1: clicking Approve renders confirmation screen with deploy warning and 5-min confirm button (no GitHub write yet).
  tgCalls.length = 0;
  const step1 = await handleTelegramWebhook(makeCbReq(kb.inline_keyboard[0][0].callback_data), env, fakeFetch, nowSec);
  assert.equal(step1.status, 200);
  assert.deepEqual(ghCalls.map(c => c[0]), ["GET"]);
  const edit1 = tgCalls.find(([m]) => m === "editMessageText")[1];
  assert.match(edit1.text, /二步确认 · 批准并合入 main/);
  assert.match(edit1.text, /高风险提示/);
  const confirmData = edit1.reply_markup.inline_keyboard[0][0].callback_data;
  assert.ok((await verifyCallback(secret, confirmData, "o/r", 42, headSha, nowSec + 60)).ok);
  assert.equal((await verifyCallback(secret, confirmData, "o/r", 42, headSha, nowSec + 301)).error, "expired");

  // Step 2 blocked if head_sha moved before confirmation.
  setHead("b".repeat(40));
  tgCalls.length = 0;
  ghCalls.length = 0;
  await handleTelegramWebhook(makeCbReq(confirmData, { text: edit1.text }), env, fakeFetch, nowSec + 10);
  assert.equal(ghCalls.length, 1, "only GET pull request runs; no label added on stale head");
  assert.match(tgCalls.find(([m]) => m === "editMessageText")[1].text, /PR 有新提交/);

  // Step 2 succeeds when head_sha matches: ONLY adds owner-approved, never merges or removes labels.
  setHead(headSha);
  tgCalls.length = 0;
  ghCalls.length = 0;
  await handleTelegramWebhook(makeCbReq(confirmData, { text: edit1.text }), env, fakeFetch, nowSec + 10);
  assert.equal(ghCalls.length, 2, "must only GET PR and POST owner-approved label (no DELETE, no merge)");
  assert.deepEqual(ghCalls[1], ["POST", "/repos/o/r/issues/42/labels", { labels: ["owner-approved"] }]);
  assert.match(tgCalls.find(([m]) => m === "editMessageText")[1].text, /已标记批准，等待检查 · aaaaaaa/);

  // Hold acts in one step.
  tgCalls.length = 0;
  ghCalls.length = 0;
  await handleTelegramWebhook(makeCbReq(kb.inline_keyboard[0][1].callback_data), env, fakeFetch, nowSec + 10);
  assert.deepEqual(ghCalls[1], ["POST", "/repos/o/r/issues/42/labels", { labels: ["do-not-merge/hold"] }]);
  assert.match(tgCalls.find(([m]) => m === "editMessageText")[1].text, /已暂缓 · aaaaaaa/);

  // Close requires two steps and patches PR state=closed.
  const closeConfirm = await signCallback(secret, "C", "o/r", 42, headSha, nowSec + 60);
  tgCalls.length = 0;
  ghCalls.length = 0;
  await handleTelegramWebhook(makeCbReq(closeConfirm, { text: edit1.text }), env, fakeFetch, nowSec + 10);
  assert.deepEqual(ghCalls[1], ["PATCH", "/repos/o/r/pulls/42", { state: "closed" }]);
  assert.match(tgCalls.find(([m]) => m === "editMessageText")[1].text, /已关闭（未合并） · aaaaaaa/);
});

test("status edits keep only the header and title above a blank line", () => {
  const heading = "🟡 YELLOW · app #7\nChange rules";
  const text = heading + "\n\nWhat changed: rules.\nWorst case: blocked.\nYour action: review.";
  assert.equal(withStatus(text, "On hold"), heading + "\n\nOn hold");
  assert.equal(withStatus(text, "已暂缓", "abcdef1234"), heading + "\n\n已暂缓 · abcdef1");
});

test("PR events localize the status in both languages", () => {
  const pull_request = { number: 42, head: { sha: "abc12345" } };
  for (const [action, name, zh, en] of [
    ["closed", "", "已关闭（未合并）", "Closed: without merging"],
    ["reopened", "", "已重新打开，等待新检查", "Reopened, wait for fresh checks"],
    ["synchronize", "", "已更新到 abc1234，请看新提交", "Updated to abc1234, review the new head"],
    ["converted_to_draft", "", "草稿，无需操作", "Draft, no action needed"],
    ["labeled", "do-not-merge/hold", "已暂缓", "On hold"],
    ["labeled", "owner-approved", "已标记批准，等待检查", "Marked owner-approved, awaiting checks"],
    ["unlabeled", "owner-approved", "已打开，等待检查", "Open, awaiting checks"],
  ]) {
    const payload = { repository: repo, pull_request, action, label: { name } };
    assert.equal(prChange(payload, "zh").status, zh);
    assert.equal(prChange(payload, "en").status, en);
  }
});

test("YELLOW uses the summary as a missing title", () => {
  const card = decisionCard({ repo: "o/r", pr: 7, tier: "YELLOW", locale: "en", brief: "Fix the rules; stale checks" });
  assert.equal(card.text.split("\n").slice(0, 3).join("\n"), "🟡 YELLOW · r #7\nFix the rules\n");
});

test("a Chinese callback edits the card in place when the PR was already merged", async () => {
  const { env, nowSec, kb, makeCbReq, fakeFetch, tgCalls } = await approvalFixture();
  const req = makeCbReq(kb.inline_keyboard[0][0].callback_data);
  const methods = [];
  await handleTelegramWebhook(req, env, async (url, init) => {
    if (url.startsWith("https://api.github.com/")) {
      methods.push(init.method);
      return Response.json({ state: "closed", merged_at: "2026-01-01", head: { sha: "abc12345" } });
    }
    return fakeFetch(url, init);
  }, nowSec);
  assert.deepEqual(methods, ["GET"]);
  assert.deepEqual(tgCalls.map(([name]) => name), ["answerCallbackQuery", "editMessageText"]);
  assert.equal(tgCalls[0][1].text, "✅ 已合并，无需操作");
  assert.equal(tgCalls[1][1].text, "🔴 RED · r #42\nAdjust auth\n\n✅ 已合并，无需操作 · abc1234");
  assert.deepEqual(tgCalls[1][1].reply_markup.inline_keyboard, []);
});

test("a short header cannot redirect a signed callback to another owner with the same repo name", async () => {
  const { env, nowSec, kb, makeCbReq, fakeFetch, ghCalls, tgCalls } = await approvalFixture();
  env.ALLOWED_OWNERS = "o,other";
  kb.inline_keyboard[1][0].url = "https://github.com/other/r/pull/42/files";
  await handleTelegramWebhook(makeCbReq(kb.inline_keyboard[0][0].callback_data), env, fakeFetch, nowSec);
  assert.deepEqual(ghCalls, []);
  assert.equal(tgCalls.length, 1);
  assert.match(tgCalls[0][1].text, /签名无效/);
});
