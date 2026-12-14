import test from "node:test";
import assert from "node:assert/strict";
import {
  buildDecisionCardPayload,
  buildInitialKeyboard,
  handleTelegramWebhook,
  telegramAlert,
} from "../src/index.js";

const repo = { full_name: "acme/app", default_branch: "main" };
const HEAD_SHA = "c".repeat(40);

function makeCommentPayload(body, number = 55) {
  return {
    action: "created",
    repository: repo,
    issue: {
      number,
      title: "Governance or trading update",
      pull_request: {},
      html_url: `https://github.com/acme/app/pull/${number}`,
    },
    comment: {
      user: { login: "cgl-agent-coordinator[bot]", type: "Bot" },
      body,
    },
  };
}

test("RED card displays [RED] tier badge and plain-language money/trading/loosening reasons", () => {
  const body = [
    "@boss needs a human: diff touches live switch, trading limit, or risk tier in `src/app.py`.",
    "",
    "**Owner Decision Card**",
    "- **Notification tier**: RED",
    "- **Independent diff brief**: 放开了实盘开关；可能导致真实下单；建议暂缓",
    "- **Diff scope**: 1 file(s) (+1/-1)",
    "- **CI checks**: 4 passed, 0 failed",
    "- **AI review**: 0 条意见（建议性）",
    "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges. Rollback via single `git revert` of squash commit.",
    "",
    `<!-- agentops-decision {"deploy":false,"head_sha":"${HEAD_SHA}","pr":55,"repo":"acme/app","tier":"RED"} -->`,
  ].join("\n");

  const zh = buildDecisionCardPayload(makeCommentPayload(body), "cgl-agent-coordinator", "zh", true);
  assert.equal(zh.tier, "RED");
  assert.equal(zh.canApprove, true);
  assert.match(zh.text, /^🔴 \[RED\] 需要你拍板 · app #55/);
  assert.match(zh.text, /涉及资金\/交易/);

  const en = buildDecisionCardPayload(makeCommentPayload(body), "cgl-agent-coordinator", "en", true);
  assert.match(en.text, /^🔴 \[RED\] Action needed · app #55/);
  assert.match(en.text, /Touches money, trading, live switches/);
});

test("Escalated YELLOW card displays [YELLOW] tier badge, maps reviewer disagreement, and stays interactive", async () => {
  const body = [
    "@boss needs a human: YELLOW AI reviewers disagreed (codex clean; blocked by deepseek: HIGH finding).",
    "",
    "**Owner Decision Card**",
    "- **Notification tier**: YELLOW",
    "- **Independent diff brief**: 收紧了策略模式；风险可控；两家审查存在分歧请人工拍板",
    "- **Diff scope**: 1 file(s) (+1/-1)",
    "- **CI checks**: 3 passed, 0 failed",
    "- **AI review**: 0 条意见（建议性）",
    "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges. Rollback via single `git revert` of squash commit.",
    "",
    `<!-- agentops-decision {"deploy":false,"head_sha":"${HEAD_SHA}","pr":56,"repo":"acme/app","tier":"YELLOW"} -->`,
  ].join("\n");

  const zh = buildDecisionCardPayload(makeCommentPayload(body, 56), "cgl-agent-coordinator", "zh", true);
  assert.equal(zh.tier, "YELLOW");
  assert.equal(zh.canApprove, true);
  assert.match(zh.text, /^🟡 \[YELLOW\] 复核升级 · app #56/);
  assert.match(zh.text, /两家独立 AI 审查意见不一致/);

  const en = buildDecisionCardPayload(makeCommentPayload(body, 56), "cgl-agent-coordinator", "en", true);
  assert.match(en.text, /^🟡 \[YELLOW\] Escalated review · app #56/);
  assert.match(en.text, /Two independent AI reviewers disagreed/);

  const kb = await buildInitialKeyboard(zh, "secret-key", 1_750_000_000);
  assert.equal(kb.inline_keyboard[0].length, 3);
});

test("GREEN card is suppressed and missing/uncertain tier defaults to RED", () => {
  const greenBody = [
    "@boss needs a human: ordinary code change.",
    "",
    "**Owner Decision Card**",
    "- **Notification tier**: GREEN",
    "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges.",
    "",
    `<!-- agentops-decision {"deploy":false,"head_sha":"${HEAD_SHA}","pr":57,"repo":"acme/app","tier":"GREEN"} -->`,
  ].join("\n");
  assert.equal(telegramAlert("issue_comment", makeCommentPayload(greenBody, 57), "acme"), null);

  const unknownBody = [
    "@boss needs a human: uncertain classification: truncated PR file list.",
    "",
    "**Owner Decision Card**",
    "- **Notification tier**: MAYBE",
    "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges.",
  ].join("\n");
  const fallback = buildDecisionCardPayload(makeCommentPayload(unknownBody, 58), "cgl-agent-coordinator", "en", false);
  assert.equal(fallback.tier, "RED");
  assert.match(fallback.text, /^🔴 \[RED\] Action needed · app #58/);
  assert.match(fallback.text, /Classification uncertain \(defaulted to RED\)/);
});

test("Two-step confirmation Cancel strips confirmation banner cleanly in both locales", async () => {
  const secret = "tg-sec";
  const nowSec = 1_750_000_000;
  const env = {
    ALLOWED_OWNERS: "acme",
    TELEGRAM_BOT_TOKEN: "tok",
    TELEGRAM_CHAT_ID: "1001",
    TELEGRAM_OWNER_USER_ID: "2002",
    TELEGRAM_WEBHOOK_SECRET: secret,
    TELEGRAM_LOCALE: "zh",
    OWNER_APPROVAL_PAT: "pat",
  };
  const body = [
    "@boss needs a human: loosens governance rule in `.github/governance/policy.json`.",
    "",
    "**Owner Decision Card**",
    "- **Notification tier**: RED",
    "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges.",
    "",
    `<!-- agentops-decision {"deploy":false,"head_sha":"${HEAD_SHA}","pr":59,"repo":"acme/app","tier":"RED"} -->`,
  ].join("\n");
  const card = buildDecisionCardPayload(makeCommentPayload(body, 59), "cgl-agent-coordinator", "zh", true);
  const kb = await buildInitialKeyboard(card, secret, nowSec);
  const tgCalls = [];
  const fakeFetch = async (url, init) => {
    tgCalls.push([url.split("/").pop(), JSON.parse(init.body)]);
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  };
  const cbReq = (data, text) =>
    new Request("https://router.example/telegram", {
      method: "POST",
      headers: { "content-type": "application/json", "x-telegram-bot-api-secret-token": secret },
      body: JSON.stringify({
        callback_query: { id: "cb", from: { id: 2002 }, data, message: { message_id: 7, chat: { id: 1001 }, text } },
      }),
    });

  await handleTelegramWebhook(cbReq(kb.inline_keyboard[0][0].callback_data, card.text), env, fakeFetch, nowSec);
  const step1 = tgCalls.find(([m]) => m === "editMessageText")[1];
  assert.match(step1.text, /⚠️ 二步确认/);
  const cancelData = step1.reply_markup.inline_keyboard[0][1].callback_data;

  tgCalls.length = 0;
  await handleTelegramWebhook(cbReq(cancelData, step1.text), env, fakeFetch, nowSec + 5);
  const restored = tgCalls.find(([m]) => m === "editMessageText")[1];
  assert.equal(restored.text, card.text);
});

test("YELLOW cap-hit escalations render clear English and Chinese reasons", () => {
  const dailyBody = [
    "@boss needs a human: YELLOW daily review cap reached (10/10); escalating to Owner without retry.",
    "",
    "**Owner Decision Card**",
    "- **Notification tier**: YELLOW",
    "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges.",
    "",
    `<!-- agentops-decision {"deploy":false,"head_sha":"${HEAD_SHA}","pr":60,"repo":"acme/app","tier":"YELLOW"} -->`,
  ].join("\n");
  const zhDaily = buildDecisionCardPayload(makeCommentPayload(dailyBody, 60), "cgl-agent-coordinator", "zh", true);
  assert.equal(zhDaily.tier, "YELLOW");
  assert.match(zhDaily.text, /YELLOW 每日 AI 复核上限已达/);

  const budgetBody = dailyBody.replace(
    "YELLOW daily review cap reached (10/10); escalating to Owner without retry.",
    "YELLOW monthly review budget ceiling reached ($5.00/$5.00); escalating to Owner without retry.",
  );
  const enBudget = buildDecisionCardPayload(makeCommentPayload(budgetBody, 61), "cgl-agent-coordinator", "en", true);
  assert.match(enBudget.text, /YELLOW monthly AI review budget ceiling reached/);
});
