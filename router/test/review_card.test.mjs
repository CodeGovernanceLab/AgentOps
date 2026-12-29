import test from "node:test";
import assert from "node:assert/strict";
import { inspectOwnerPr } from "../src/owner_evidence.js";

const head = "a".repeat(40), old = "b".repeat(40), base = "c".repeat(40);
const owner = { type: "User", login: "owner" };
const label = { name: "owner-approved" };
const env = { OWNER_LOGIN: "owner", COORDINATOR_LOGIN: "coord" };

function inspect(state) {
  const body = "<!-- agentops-state " + JSON.stringify({ _head: head, required_checks: ["ci"], ...state }) + " -->";
  const pr = {
    number: 7, title: "Change", user: { type: "Bot" }, state: "open", labels: [label], mergeable_state: "blocked",
    head: { sha: head }, base: { ref: "main", sha: base },
  };
  const ci = { id: 1, name: "ci", status: "completed", conclusion: "success" };
  const answers = {
    "pulls/7": pr, "issues/7/comments": [{ user: { type: "Bot", login: "coord[bot]" }, body }], "pulls/7/files": [],
    "issues/7/timeline": [{ event: "committed", sha: head }, { id: 3, event: "labeled", actor: owner, label }],
    "branches/main": { name: "main", commit: { sha: base }, protection: {} },
    "rules/branches/main": [{ type: "pull_request", parameters: { required_approving_review_count: 1 } }],
    ["commits/" + head + "/check-runs"]: { total_count: 1, check_runs: [ci] },
    ["commits/" + head + "/status"]: { statuses: [] }, ["commits/" + head + "/statuses"]: [],
  };
  const get = async path => {
    const key = path.split("?")[0];
    if (!Object.hasOwn(answers, key)) throw Error("Unexpected path " + key);
    return answers[key];
  };
  return inspectOwnerPr(env, { get, pages: get }, { repo: "acme/service", pr: 7, head });
}

test("no review card while Autoland can still merge by itself", async () => {
  assert.equal(await inspect({}), null);
  assert.equal(await inspect({ merge_refused_head: old }), null);
});

test("a review card once GitHub refused the merge of this head", async () => {
  assert.equal((await inspect({ merge_refused_head: head }))?.kind, "review");
});
