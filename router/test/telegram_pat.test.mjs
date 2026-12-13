import test from "node:test";
import assert from "node:assert/strict";

import { resolveOwnerPat } from "../src/telegram.js";

test("resolveOwnerPat routes by JSON org map, per-org env var, and legacy single PAT", () => {
  const mapEnv = {
    OWNER_APPROVAL_PATS: JSON.stringify({
      CodeGovernanceLab: "pat-cgl",
      QuantStrategyLab: "pat-qsl",
    }),
    OWNER_APPROVAL_PAT_PIGBIBI: "pat-pigbibi",
    OWNER_APPROVAL_PAT: "pat-default",
  };
  assert.equal(resolveOwnerPat(mapEnv, "CodeGovernanceLab/AgentOps"), "pat-cgl");
  assert.equal(resolveOwnerPat(mapEnv, "quantstrategylab/QuantPlatformKit"), "pat-qsl");
  assert.equal(resolveOwnerPat(mapEnv, "Pigbibi/TelegramAgentBot"), "pat-pigbibi");
  assert.equal(resolveOwnerPat(mapEnv, "GdeiAssistant/GdeiAssistant"), "pat-default");
});

test("resolveOwnerPat tolerates malformed JSON map and falls back safely", () => {
  const env = {
    OWNER_APPROVAL_PATS: "{bad-json",
    OWNER_APPROVAL_PAT_QUANTSTRATEGYLAB: "pat-qsl-direct",
    OWNER_APPROVAL_PAT: "pat-fallback",
  };
  assert.equal(resolveOwnerPat(env, "QuantStrategyLab/QuantRuntimeSettings"), "pat-qsl-direct");
  assert.equal(resolveOwnerPat(env, "CodeGovernanceLab/AgentOps"), "pat-fallback");
  assert.equal(resolveOwnerPat({}, "CodeGovernanceLab/AgentOps"), "");
});
