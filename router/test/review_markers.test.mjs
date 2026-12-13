import assert from "node:assert/strict";
import test from "node:test";
import { targets } from "../src/index.js";

const BUILDER = "agentops-builder[bot]";
const OWNERS = "acme";
const REVIEWERS = "reviewer-a[bot] reviewer-b[bot]";

function makeCommentEvent(body, overrides = {}) {
  return {
    action: "edited",
    repository: { full_name: "acme/app", default_branch: "main" },
    issue: {
      number: 42,
      state: "open",
      user: { login: BUILDER },
      pull_request: { url: "https://api.github.com/repos/acme/app/pulls/42" },
    },
    comment: {
      user: { login: "reviewer-a[bot]", type: "Bot" },
      body,
    },
    ...overrides,
  };
}

test("targets: issue_comment dispatches on codex-review-state and codex-review-receipt", () => {
  assert.deepEqual(
    targets(
      "issue_comment",
      makeCommentEvent('<!-- codex-review-state:v1 {"code_review":{"status":"completed"}} -->'),
      BUILDER,
      OWNERS,
      REVIEWERS,
    ),
    [{ repo: "acme/app", ref: "42" }],
  );
  assert.deepEqual(
    targets(
      "issue_comment",
      makeCommentEvent('<!-- codex-review-receipt:v1 {"review":{"status":"completed"}} -->', { action: "created" }),
      BUILDER,
      OWNERS,
      REVIEWERS,
    ),
    [{ repo: "acme/app", ref: "42" }],
  );
  assert.deepEqual(
    targets(
      "issue_comment",
      makeCommentEvent("mentions codex-review-state in prose"),
      BUILDER,
      OWNERS,
      REVIEWERS,
    ),
    [],
  );
});
