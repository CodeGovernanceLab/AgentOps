import test from "node:test";
import assert from "node:assert/strict";
import {
  buildExternalPrNotice,
  deliverExternalPrNotice,
  externalPrReviewTargets,
  isExternalPr,
  targets,
  autofixTargets,
} from "../src/index.js";

const HEAD = "a".repeat(40);
const AUTHORS = "agentops-builder[bot] owner-user dependabot[bot]";

function prPayload(overrides = {}) {
  return {
    action: "opened",
    repository: { full_name: "acme/app", default_branch: "main" },
    pull_request: {
      number: 77,
      state: "open",
      draft: false,
      title: "Fix typo in parser",
      html_url: "https://github.com/acme/app/pull/77",
      user: { login: "outside-dev", type: "User" },
      head: { sha: HEAD, repo: { full_name: "outside-dev/app" } },
      ...overrides.pull_request,
    },
    ...overrides,
  };
}

test("external PRs are detected accurately and never enter Autoland or Autofix targets", () => {
  const payload = prPayload();
  assert.equal(isExternalPr(payload.pull_request, AUTHORS), true);
  assert.deepEqual(targets("pull_request", payload, AUTHORS, "acme"), []);
  assert.deepEqual(autofixTargets("pull_request", { ...payload, action: "labeled", label: { name: "agent:needs-fix" } }, AUTHORS, "acme"), []);

  // Allowlisted authors, coordinator bot, drafts, and closed PRs are not treated as external.
  for (const login of ["agentops-builder[bot]", "owner-user", "dependabot[bot]", "cgl-agent-coordinator[bot]"]) {
    assert.equal(isExternalPr({ ...payload.pull_request, user: { login } }, AUTHORS), false);
  }
  assert.equal(isExternalPr({ ...payload.pull_request, draft: true }, AUTHORS), false);
  assert.equal(isExternalPr({ ...payload.pull_request, state: "closed" }, AUTHORS), false);
});

test("buildExternalPrNotice formats bilingual alerts and filters invalid events", () => {
  const payload = prPayload();
  const zh = buildExternalPrNotice(payload, AUTHORS, "acme", "zh");
  assert.ok(zh);
  assert.match(zh.text, /外部 PR · acme\/app#77/);
  assert.match(zh.text, /outside-dev（跨仓 Fork）/);
  assert.match(zh.text, /Autoland 与 Autofix 已自动跳过/);

  const en = buildExternalPrNotice(payload, AUTHORS, "acme", "en");
  assert.ok(en);
  assert.match(en.text, /External PR · acme\/app#77/);
  assert.match(en.text, /cross-repo fork/);

  // Synchronize does not re-page Telegram; disallowed owners and internal authors return null.
  assert.equal(buildExternalPrNotice(prPayload({ action: "synchronize" }), AUTHORS, "acme", "zh"), null);
  assert.equal(buildExternalPrNotice(payload, AUTHORS, "other-org", "zh"), null);
  assert.equal(buildExternalPrNotice(prPayload({ pull_request: { user: { login: "owner-user" } } }), AUTHORS, "acme", "zh"), null);
});

test("externalPrReviewTargets dispatches opened, ready_for_review, and synchronize for external PRs only", () => {
  for (const action of ["opened", "ready_for_review", "synchronize"]) {
    assert.deepEqual(
      externalPrReviewTargets("pull_request", prPayload({ action }), AUTHORS, "acme"),
      [{ repo: "acme/app", pr: "77", head_sha: HEAD }],
    );
  }
  assert.deepEqual(externalPrReviewTargets("pull_request", prPayload({ action: "labeled" }), AUTHORS, "acme"), []);
  assert.deepEqual(
    externalPrReviewTargets("pull_request", prPayload({ pull_request: { user: { login: "agentops-builder[bot]" } } }), AUTHORS, "acme"),
    [],
  );
  assert.deepEqual(externalPrReviewTargets("pull_request", prPayload(), AUTHORS, "other-org"), []);
});

test("deliverExternalPrNotice sends Telegram message without interactive approval buttons", async () => {
  const calls = [];
  const fakeFetch = async (url, init) => {
    calls.push({ url, body: JSON.parse(init.body) });
    return Response.json({ ok: true, result: { message_id: 99 } });
  };
  const env = {
    ALLOWED_OWNERS: "acme",
    BUILDER_LOGIN: AUTHORS,
    TELEGRAM_BOT_TOKEN: "tok",
    TELEGRAM_CHAT_ID: "123",
  };
  const sent = await deliverExternalPrNotice(prPayload(), env, "zh", fakeFetch);
  assert.equal(sent, true);
  assert.equal(calls.length, 1);
  assert.equal(calls[0].body.reply_markup, undefined);
  assert.match(calls[0].body.text, /acme\/app#77/);
});
