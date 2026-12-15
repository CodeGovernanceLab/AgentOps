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
  const nonInteractiveEn = buildDecisionCardPayload(payload, "cgl-agent-coordinator", "en", false);
  const interactiveEn = buildDecisionCardPayload(payload, "cgl-agent-coordinator", "en", true);
  assert.match(nonInteractiveEn.text, /Your action: Review and add owner-approved on GitHub/);
  assert.match(interactiveEn.text, /Your action: Review the diff and approve, hold or close/);
  const compactZh = buildDecisionCardPayload(payload, "cgl-agent-coordinator", "zh", true);
  assert.equal(compactZh.text.split("\n").length, 3);
  assert.doesNotMatch(compactZh.text, /👉 操作：|^Head:/m);
});
