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

test("RED card separates badge, subject and facts in both locales and keeps the full diff URL", async () => {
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
  const zhLines = zh.text.split("\n");
  assert.deepEqual(zhLines, [
    "🔴 高风险 · app #55",
    "放开了实盘开关",
    "",
    "最坏情况：可能导致真实下单",
    "下一步：请核对差异后选择批准、暂缓或关闭",
  ]);
  assert.doesNotMatch(zh.text, /📌 干了什么|⚠️ 最大风险|💡 建议|📎 体检|AI提醒/);

  const boldFallbackBody = body.replace(
    "- **Independent diff brief**: 放开了实盘开关；可能导致真实下单；建议暂缓",
    "- **Decision summary**: **B1 — hold lease.** Keeps the run lease until persisted.",
  );
  const boldCard = buildDecisionCardPayload(makeCommentPayload(boldFallbackBody), "cgl-agent-coordinator", "zh", true);
  assert.match(boldCard.text, /^改了什么：B1 — hold lease$/m);
  assert.doesNotMatch(boldCard.text, /\*\*/);

  const en = buildDecisionCardPayload(makeCommentPayload(body), "cgl-agent-coordinator", "en", true);
  assert.deepEqual(en.text.split("\n"), [
    "🔴 RED · app #55",
    "Governance or trading update",
    "",
    "What changed: 放开了实盘开关",
    "Worst case: 可能导致真实下单",
    "Next step: Review the diff and approve, hold or close",
  ]);
  const kb = await buildInitialKeyboard(en, "test");
  assert.equal(kb.inline_keyboard[1][0].url, "https://github.com/acme/app/pull/55/files");
});

test("Escalated YELLOW cards are suppressed from immediate Telegram push (batched into daily digest)", () => {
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

  assert.equal(buildDecisionCardPayload(makeCommentPayload(body, 56), "cgl-agent-coordinator", "zh", true), null);
  assert.equal(buildDecisionCardPayload(makeCommentPayload(body, 56), "cgl-agent-coordinator", "en", true), null);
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
  assert.match(fallback.text, /^🔴 RED · app #58/);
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
    if (url.startsWith("https://api.github.com/")) return Response.json({ state: "open", head: { sha: HEAD_SHA } });
    tgCalls.push([url.split("/").pop(), JSON.parse(init.body)]);
    return new Response(JSON.stringify({ ok: true }), { status: 200 });
  };
  const cbReq = (data, text, reply_markup) =>
    new Request("https://router.example/telegram", {
      method: "POST",
      headers: { "content-type": "application/json", "x-telegram-bot-api-secret-token": secret },
      body: JSON.stringify({
        callback_query: { id: "cb", from: { id: 2002 }, data, message: { message_id: 7, chat: { id: 1001 }, text, reply_markup } },
      }),
    });

  await handleTelegramWebhook(cbReq(kb.inline_keyboard[0][0].callback_data, card.text, kb), env, fakeFetch, nowSec);
  const step1 = tgCalls.find(([m]) => m === "editMessageText")[1];
  assert.ok(step1.text.startsWith(card.text + "\n\n⚠️"));
  assert.match(step1.text, /⚠️ 二步确认：5 分钟内/);
  const cancelData = step1.reply_markup.inline_keyboard[0][1].callback_data;

  tgCalls.length = 0;
  await handleTelegramWebhook(cbReq(cancelData, step1.text, step1.reply_markup), env, fakeFetch, nowSec + 5);
  const restored = tgCalls.find(([m]) => m === "editMessageText")[1];
  assert.equal(restored.text, card.text);
});

test("YELLOW cap-hit escalations are suppressed from immediate Telegram push (daily digest only)", () => {
  const dailyBody = [
    "@boss needs a human: YELLOW daily review cap reached (10/10); escalating to Owner without retry.",
    "",
    "**Owner Decision Card**",
    "- **Notification tier**: YELLOW",
    "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges.",
    "",
    `<!-- agentops-decision {"deploy":false,"head_sha":"${HEAD_SHA}","pr":60,"repo":"acme/app","tier":"YELLOW"} -->`,
  ].join("\n");
  assert.equal(buildDecisionCardPayload(makeCommentPayload(dailyBody, 60), "cgl-agent-coordinator", "zh", true), null);

  const budgetBody = dailyBody.replace(
    "YELLOW daily review cap reached (10/10); escalating to Owner without retry.",
    "YELLOW monthly review budget ceiling reached ($5.00/$5.00); escalating to Owner without retry.",
  );
  assert.equal(buildDecisionCardPayload(makeCommentPayload(budgetBody, 61), "cgl-agent-coordinator", "en", true), null);
});

test("RED PR card with failing/pending CI or ci_passed=false is suppressed, while urgent production incidents still alert", () => {
  const failingCiBody = [
    "@boss needs a human: touches production deploy workflow.",
    "",
    "**Owner Decision Card**",
    "- **Notification tier**: RED",
    "- **Diff scope**: 1 file(s) (+2/-1)",
    "- **CI checks**: 3 passed, 1 failed",
    "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges.",
    "",
    `<!-- agentops-decision {"ci_passed":false,"deploy":true,"head_sha":"${HEAD_SHA}","pr":62,"repo":"acme/app","tier":"RED","urgency":"immediate"} -->`,
  ].join("\n");
  assert.equal(buildDecisionCardPayload(makeCommentPayload(failingCiBody, 62), "cgl-agent-coordinator", "zh", true), null);

  const pendingCiBody = failingCiBody
    .replace("- **CI checks**: 3 passed, 1 failed", "- **CI checks**: pending")
    .replace('"ci_passed":false,', "");
  assert.equal(buildDecisionCardPayload(makeCommentPayload(pendingCiBody, 63), "cgl-agent-coordinator", "en", true), null);

  // Urgent production / funds-path workflow incident still alerts immediately (unaffected by PR card CI gate).
  const wfPayload = {
    action: "completed",
    repository: { full_name: "QuantStrategyLab/InteractiveBrokersPlatform", default_branch: "main" },
    workflow_run: {
      id: 9001,
      name: "Execution Report Heartbeat",
      path: ".github/workflows/execution-report-heartbeat-protected.yml",
      event: "schedule",
      head_branch: "main",
      conclusion: "failure",
      html_url: "https://github.com/QuantStrategyLab/InteractiveBrokersPlatform/actions/runs/9001",
    },
  };
  const incident = telegramAlert("workflow_run", wfPayload, "QuantStrategyLab", "cgl-agent-coordinator", "", "zh");
  assert.ok(incident);
  assert.match(incident, /生产运行告警/);
});

test("Chinese RED card shows AI caution in the risk line ONLY for concrete diff problems, never for pending/approval-gate checks", () => {
  const makeZhCard = (brief, aiReview = "0 条意见（建议性）") => buildDecisionCardPayload(makeCommentPayload([
    "@boss needs a human: touches production deploy workflow.",
    "",
    "**Owner Decision Card**",
    "- **Notification tier**: RED",
    `- **Independent diff brief**: ${brief}`,
    "- **Diff scope**: 2 file(s) (+15/-3)",
    "- **CI checks**: 5 passed, 0 failed",
    `- **AI review**: ${aiReview}`,
    "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges. Rollback via single `git revert` of squash commit.",
    "",
    `<!-- agentops-decision {"ci_passed":true,"deploy":true,"head_sha":"${HEAD_SHA}","pr":64,"repo":"acme/app","tier":"RED","urgency":"immediate"} -->`,
  ].join("\n"), 64), "cgl-agent-coordinator", "zh", true);

  // 1) Generic hold/CI/risk-gate comment in part 3 -> suppressed; the heading and two facts stay.
  const ciNoise = makeZhCard("新增部署审批环境；仅影响发布流程，可一键回滚；建议先暂缓，等 risk-gate 和 CI 全绿");
  assert.equal(ciNoise.text.split("\n").length, 5);
  assert.doesNotMatch(ciNoise.text, /AI提醒/);

  // 2) Pending / approval-gate mention even with explicit prefix -> suppressed.
  const gateNoise = makeZhCard("新增部署审批环境；影响发布流程，可一键回滚；问题：仍在等待 owner-approved 审批门禁");
  assert.equal(gateNoise.text.split("\n").length, 5);
  assert.doesNotMatch(gateNoise.text, /AI提醒/);

  // 3) Concrete diff defect -> shown in the risk line.
  const realBug = makeZhCard("修改部署环境权限校验；若误判可能放行非主干部署，可回滚；问题：权限判断漏掉空值校验，可能导致越权");
  assert.match(realBug.text, /^最坏情况：权限判断漏掉空值校验，可能导致越权/m);

  // 4) Points that are numbered but not separated by a semicolon keep their own lines.
  const numbered = makeZhCard("1) 把测试改到自建机。 2) 风险：自建机停机时检查会卡住；改动可一键回滚。");
  assert.deepEqual(numbered.text.split("\n").slice(1, 4), ["把测试改到自建机", "", "最坏情况：自建机停机时检查会卡住（涉及部署）"]);
  assert.match(makeZhCard("调整上限；1.5% 的订单可能被误拒").text, /^最坏情况：1\.5% 的订单可能被误拒/m);
});
