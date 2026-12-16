// Private REST captures stay outside the repository. CI uses minimal synthetic
// equivalents of the same cases, with no captured identifiers or comment text.
import { existsSync, readdirSync, readFileSync } from "node:fs";
import { createHmac, generateKeyPairSync } from "node:crypto";
import worker, { ApprovalBatchStore } from "../src/index.js";

const root = new URL("../../../fixtures/", import.meta.url);
const label = { name: "owner-approved" };
const stateMarker = "<!-- agentops-state ";

function synthetic(number) {
  const head = "a".repeat(40), base = "b".repeat(40), old = "c".repeat(40);
  const user = { login: "coord[bot]", type: "Bot" };
  const stale = number !== 322, behind = number !== 105;
  const commit = sha => ({ event: "committed", sha });
  const approval = { id: 10, event: "labeled", label, actor: { login: "owner", type: "User" } };
  const repo = { full_name: "org/service" + number, default_branch: "main" };
  const pull = { number, state: "open", mergeable_state: "blocked", user: { login: "builder[bot]", type: "Bot" },
    base: { sha: base, ref: "main", repo }, head: { sha: head }, labels: [label, { name: "documentation" }] };
  const state = { _head: head, escalated_head: head, escalated_can_approve: true, required_checks: ["test"] };
  const runs = [{ id: 1, name: "test", status: "completed", conclusion: "success" }];
  if (behind) runs.push({ id: 2, status: "completed", name: "Evaluate PR governance", conclusion: "cancelled",
    app: { slug: "github-actions" } });
  return {
    pull, files: [], rules: [], "check-runs": { total_count: runs.length, check_runs: runs },
    comments: [{ user, performed_via_github_app: { id: 7, slug: "coord" }, body: stateMarker + JSON.stringify(state) + " -->" }],
    timeline: stale ? [commit(old), approval, commit(head)] : [commit(head), approval],
    branch: { name: "main", commit: { sha: behind ? "d".repeat(40) : base } }, compare: { behind_by: 0 },
    statuses: behind ? [{ id: 3, context: "risk-gate", state: "failure", creator: { login: "github-actions[bot]" },
      description: stale ? "R2: needs owner-approved" : "R2: base-outdated" }] : [],
  };
}

export function snapshot(number) {
  const dir = existsSync(root) && readdirSync(root).find(name => name.endsWith("_" + number));
  if (!dir) return synthetic(number);
  const files = ["pull", "comments", "timeline", "rules", "branch", "compare", "files", "check-runs", "statuses"];
  return Object.fromEntries(files.map(name => [name, JSON.parse(readFileSync(new URL(dir + "/" + name + ".json", root)))]));
}

function read(w, path) {
  const d = w.data, { number, base, head } = d.pull;
  const routes = {
    ["pulls/" + number]: d.pull, ["pulls/" + number + "/files"]: d.files,
    ["issues/" + number + "/comments"]: d.comments, ["issues/" + number + "/timeline"]: d.timeline,
    ["commits/" + head.sha + "/check-runs"]: d["check-runs"], ["commits/" + head.sha + "/statuses"]: d.statuses,
    ["rules/branches/" + base.ref]: d.rules, ["branches/" + base.ref]: d.branch,
    ["compare/" + base.sha + "..." + head.sha]: d.compare,
  };
  if (Object.hasOwn(routes, path)) return Response.json(routes[path]);
  // The capture includes only the old base comparison. Model a separate
  // response exclusively for the exact live tip and PR head.
  if (path === "compare/" + d.branch.commit.sha + "..." + head.sha) {
    w.liveComparisons++;
    return Response.json({ base_commit: { sha: d.branch.commit.sha }, behind_by: w.behind });
  }
  throw Error("Unexpected GitHub read");
}

function namespace(w) {
  return { idFromName: key => key, get(key) {
    if (w.objects.has(key)) return w.objects.get(key);
    const data = new Map();
    const storage = {
      get: k => structuredClone(data.get(k)), put: (k, v) => data.set(k, structuredClone(v)),
      delete: k => data.delete(k), list: ({ prefix }) => new Map([...data].filter(([k]) => k.startsWith(prefix))),
      setAlarm: time => { storage.time = time; }, getAlarm: () => storage.time,
    };
    const obj = new ApprovalBatchStore({ storage }, w.env);
    const stub = { data, storage, alarm: () => obj.alarm(), fetch: (url, init) => obj.fetch(new Request(url, init)) };
    w.objects.set(key, stub);
    return stub;
  } };
}

export function webhook(env, event, payload) {
  const body = JSON.stringify(payload);
  const sig = createHmac("sha256", env.WEBHOOK_SECRET).update(body).digest("hex");
  return worker.fetch(new Request("https://router.example/", {
    method: "POST", body, headers: { "x-github-event": event, "x-hub-signature-256": "sha256=" + sig },
  }), env);
}

const key = generateKeyPairSync("rsa", { modulusLength: 2048 }).privateKey.export({ format: "pem", type: "pkcs8" });
function network(w, url, init) {
  const { hostname, pathname } = new URL(url);
  if (hostname === "api.telegram.org") {
    const msg = JSON.parse(init.body);
    w.telegram.push({ method: pathname.split("/").at(-1), ...msg });
    return Response.json({ ok: true, result: { message_id: w.telegram.length } });
  }
  if (pathname === "/repos/org/router/installation") return Response.json({ id: 9 });
  if (pathname === "/app/installations/9/access_tokens") return Response.json({ token: "dispatch-test" });
  if (pathname === "/repos/org/router/dispatches" && init.headers.authorization === "Bearer dispatch-test") {
    w.dispatches.push(JSON.parse(init.body));
    return new Response(null, { status: w.dispatchStatus });
  }
  if (!pathname.startsWith("/repos/" + w.repo + "/") || init.headers.authorization !== "Bearer read-test") {
    throw Error("Unexpected repository or authorization");
  }
  const path = pathname.slice(("/repos/" + w.repo + "/").length);
  if (init.method === "GET") return read(w, path);
  w.writes.push([init.method, path, init.body && JSON.parse(init.body)]);
  return Response.json({}, { status: 202 });
}

export function replay(t, number) {
  const data = snapshot(number), pr = data.pull, repository = pr.base.repo;
  const repo = repository.full_name, org = repo.split("/")[0];
  const state = data.comments.find(c => c.body.startsWith(stateMarker));
  const actor = data.timeline.find(e => e.event === "labeled" && e.label.name === label.name).actor;
  const env = {
    OWNER_LOGIN: actor.login, ALLOWED_OWNERS: org, BUILDER_LOGIN: pr.user.login,
    COORDINATOR_LOGIN: state.user.login, COORDINATOR_APP_ID: String(state.performed_via_github_app.id),
    OWNER_APPROVAL_PATS: JSON.stringify({ [org + "GovOps"]: "other-test", [org]: "read-test" }),
    DISPATCH_REPO: "org/router", COORDINATOR_PRIVATE_KEY: key, WEBHOOK_SECRET: "webhook",
    TELEGRAM_BOT_TOKEN: "test", TELEGRAM_CHAT_ID: "1", TELEGRAM_OWNER_USER_ID: "2",
    TELEGRAM_WEBHOOK_SECRET: "telegram", TELEGRAM_LOCALE: "zh",
  };
  const w = { env, data, state, repo, objects: new Map(), dispatches: [], dispatchStatus: 204,
    telegram: [], writes: [], liveComparisons: 0, behind: 1,
    label: (name = "documentation") => webhook(env, "pull_request", {
      repository, action: "labeled", label: { name }, pull_request: pr,
    }) };
  env.APPROVAL_BATCH_STORE = namespace(w);
  t.mock.method(globalThis, "fetch", (url, init) => network(w, url, init));
  return w;
}
