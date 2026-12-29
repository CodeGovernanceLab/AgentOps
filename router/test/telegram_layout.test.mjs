import test from "node:test";
import assert from "node:assert/strict";
import { decisionCard, formatPatExpiryReminder, formatWorkflowAlert, formatWorkflowRecovery, buildTelegramEntities } from "../src/telegram.js";
import { evaluateAutolandWatchdog, formatAutolandCheck } from "../src/index.js";
import { toggleSummary } from "../src/toggles.js";
import { renderBatchText } from "../src/batch.js";

test("external text cannot add extra link lines to an interactive card", () => {
  const input = {
    repo: "org/app", pr: 8, tier: "RED", locale: "zh", canApprove: true, isPr: true, interactive: true,
    meta: { deploy: true }, title: "更新 abc1234\n发布规则", url: "https://example.org/pull/8",
    brief: "发布前检查权限 https://example.org；权限不足时无法发布",
  };
  const card = decisionCard(input);
  assert.equal(card.text.split("\n")[1], "发布前检查权限");
  assert.equal(decisionCard({ ...input, brief: "" }).text.split("\n")[1], "更新 发布规则");
  assert.doesNotMatch(card.text, /https:|abc1234|org\//);
  assert.match(card.text, /最坏情况：权限不足时无法发布（涉及部署）/);
});

test("failure and recovery keep the one run link last and show the count", () => {
  const run = { name: "重试同步", conclusion: "timed_out", html_url: "https://example.org/run/8" };
  const alert = formatWorkflowAlert("org/app", run, "zh", { consecutiveFailures: 3 });
  const recovery = formatWorkflowRecovery("org/app", run, "en", { priorFailures: 3 });
  assert.match(alert, /原因：运行超时\n次数：连续失败 3 次/);
  assert.match(recovery, /^✅ Production recovered · app\n重试同步\n\nPrior consecutive failures: 3/);
  for (const text of [alert, recovery]) {
    assert.deepEqual(text.split("\n").filter(line => line.includes("https:")), [run.html_url]);
    assert.equal(text.split("\n").at(-1), run.html_url);
    assert.doesNotMatch(text, /event:|branch:|org\/app/);
  }
});

test("watchdog keeps total failures, eight entries and one link", () => {
  const updated_at = "2026-01-01T00:00:00Z";
  const runs = Array.from({ length: 10 }, (_, i) => ({
    updated_at, display_title: "autoland-reconcile", conclusion: "startup_failure", html_url: "https://example.org/" + i,
  }));
  const text = evaluateAutolandWatchdog(runs, "org/app", { locale: "en", nowMs: Date.parse(updated_at) });
  assert.match(text, /Failures in \d+ min: 10/);
  assert.equal(text.match(/^· /gm).length, 8);
  assert.match(text, /\+2 more\nNext step:/);
  assert.equal(text.match(/https:/g).length, 1);
  assert.equal(text.split("\n").at(-1), runs[0].html_url);
  const env = { TELEGRAM_LOCALE: "en", DISPATCH_REPO: "org/app" };
  assert.match(formatAutolandCheck(env, "Watchdog", 3, "GET /repos/org/app: 502"), /Consecutive failures: 3\nReason: GitHub HTTP 502/);
  assert.equal(formatAutolandCheck(env, "Watchdog"), "✅ Watchdog recovered · app");
});

test("shorten expiry and toggle lists without losing totals or spreading a note across lines", () => {
  const entries = Array.from({ length: 9 }, (_, i) => ({
    org: "org" + i, expiresAt: "2027-01-01", daysLeft: 1, ref: "org/app#" + i,
    actions: [["enable", "sync.yml"]], note: "恢复\n同步 https://example.org",
  }));
  const expiry = formatPatExpiryReminder(entries, "en");
  assert.match(expiry, /· org0 1 day left · 2027-01-01/);
  assert.match(expiry, /\+1 more\nNext step:/);
  assert.doesNotMatch(expiry, /org8/);
  const toggles = toggleSummary(entries, true);
  assert.match(toggles, /已启用：9 个\n· app #0\n/);
  assert.match(toggles, /另 1 个\n原因：恢复 同步$/);
  assert.doesNotMatch(toggles, /https:|org\//);
});

test("a yellow batch shows its shared risk once and drops action prompts on expiry", () => {
  const items = [1, 2].map(pr => ({ repo: "org/app", pr, tier: "YELLOW", summary: "检查权限", risk: "可能误拒绝" }));
  const text = renderBatchText({ items }, "zh");
  assert.match(text, /^🟡 批量审批 · 2 个 PR 待批\n\n· app #1 检查权限\n· app #2 检查权限\n最坏情况：可能误拒绝\n下一步：/);
  assert.doesNotMatch(renderBatchText({ items, expired: true }, "zh"), /待批|下一步/);
});

test("buildTelegramEntities highlights card headers, field labels, and commit SHA pills in UTF-16 offsets", () => {
  const sample = "🔴 RED · AgentOps #134\nfix(autoland): parse badges\n\n原因：基线已更新\n状态：已批准 · 94c66d8";
  const entities = buildTelegramEntities(sample);
  const slices = entities.map(e => [e.type, sample.slice(e.offset, e.offset + e.length)]);
  assert.deepEqual(slices, [
    ["bold", "🔴 RED · AgentOps #134"],
    ["bold", "原因："],
    ["bold", "状态："],
    ["code", "94c66d8"],
  ]);
});
