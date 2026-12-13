import test from "node:test";
import assert from "node:assert/strict";

import { buildDecisionCardPayload, resolveOwnerPat } from "../src/telegram.js";

test("resolveOwnerPat routes by JSON org map, per-org env var, and legacy single PAT", () => {
  const mapEnv = {
    OWNER_APPROVAL_PATS: JSON.stringify({
      OrgAlpha: "pat-alpha",
      OrgBeta: "pat-beta",
    }),
    OWNER_APPROVAL_PAT_USERGAMMA: "pat-gamma",
    OWNER_APPROVAL_PAT: "pat-default",
  };
  assert.equal(resolveOwnerPat(mapEnv, "OrgAlpha/RepoOne"), "pat-alpha");
  assert.equal(resolveOwnerPat(mapEnv, "orgbeta/RepoTwo"), "pat-beta");
  assert.equal(resolveOwnerPat(mapEnv, "UserGamma/Tool"), "pat-gamma");
  assert.equal(resolveOwnerPat(mapEnv, "OrgDelta/Web"), "pat-default");
});

test("resolveOwnerPat tolerates malformed JSON map and falls back safely", () => {
  const env = {
    OWNER_APPROVAL_PATS: "{bad-json",
    OWNER_APPROVAL_PAT_ORGBETA: "pat-beta-direct",
    OWNER_APPROVAL_PAT: "pat-fallback",
  };
  assert.equal(resolveOwnerPat(env, "OrgBeta/RepoTwo"), "pat-beta-direct");
  assert.equal(resolveOwnerPat(env, "OrgAlpha/RepoOne"), "pat-fallback");
  assert.equal(resolveOwnerPat({}, "OrgAlpha/RepoOne"), "");
});

test("buildDecisionCardPayload keeps next-step guidance when interactive buttons are disabled", () => {
  const headSha = "b".repeat(40);
  const payload = {
    action: "created",
    repository: { full_name: "OrgAlpha/RepoOne" },
    issue: { number: 5, title: "Adjust policy", pull_request: {}, html_url: "https://github.com/OrgAlpha/RepoOne/pull/5" },
    comment: {
      user: { login: "cgl-agent-coordinator[bot]", type: "Bot" },
      body: [
        "@boss needs a human: changes owner paths.",
        "",
        "- **Action / rollback**: Add `owner-approved` to approve; Autoland then merges.",
        "",
        `<!-- agentops-decision {"deploy":false,"head_sha":"${headSha}","pr":5,"repo":"OrgAlpha/RepoOne"} -->`,
      ].join("\n"),
    },
  };
  const nonInteractive = buildDecisionCardPayload(payload, "cgl-agent-coordinator", "zh", false);
  const interactive = buildDecisionCardPayload(payload, "cgl-agent-coordinator", "zh", true);
  assert.match(nonInteractive.text, /操作：/);
  assert.doesNotMatch(interactive.text, /操作：/);
  assert.doesNotMatch(interactive.text, /^Head:/m);
});

test("buildDecisionCardPayload translates private gate missing, strips numbering, and simplifies CI wording", () => {
  const headSha = "c".repeat(40);
  const payload = {
    action: "created",
    repository: { full_name: "OrgAlpha/RepoOne" },
    issue: { number: 9, title: "ci: scope", pull_request: {}, html_url: "https://github.com/OrgAlpha/RepoOne/pull/9" },
    comment: {
      user: { login: "cgl-agent-coordinator[bot]", type: "Bot" },
      body: [
        "@boss needs a human: private gate missing.",
        "",
        "- **Independent diff brief**: 1) 给仓库加一条防呆检查；2) 正常混合提交可能被误拦；3) 无法直接批准，建议关闭",
        "- **Diff scope**: 2 file(s) (+180/-0)",
        "- **CI checks**: 429 passed, 0 failed",
        "- **Action / rollback**: Review blockers below and push fix or comment guidance.",
        "",
        `<!-- agentops-decision {"deploy":false,"head_sha":"${headSha}","pr":9,"repo":"OrgAlpha/RepoOne"} -->`,
      ].join("\n"),
    },
  };
  const card = buildDecisionCardPayload(payload, "cgl-agent-coordinator", "zh", true);
  assert.match(card.text, /🔴 RepoOne #9（仓库缺配置，不能自动合）/);
  assert.doesNotMatch(card.text, /private gate missing/);
  assert.match(card.text, /想做什么：给仓库加一条防呆检查/);
  assert.match(card.text, /最坏后果：正常混合提交可能被误拦/);
  assert.match(card.text, /建议你点：无法直接批准，建议关闭/);
  assert.match(card.text, /自动检查全过 · 改 2 个文件 · https:\/\/github\.com\/OrgAlpha\/RepoOne\/pull\/9/);
  assert.doesNotMatch(card.text, /429/);
  assert.doesNotMatch(card.text, /操作：/);
});
