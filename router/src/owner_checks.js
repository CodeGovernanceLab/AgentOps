// Manual merge must check the approval gates too. Batch approval deliberately skips them.
import { hex } from "./signature.js";

const BASE = /\bbase-outdated\b/i;
const APPROVAL = /^(risk-gate|clearing-label|evaluate pr governance|record the head a clearing label was added to|pr risk gate|owner[- ]approval)$/i;
const PASSED = new Set(["success", "neutral", "skipped"]);
// A ruleset can pin a required check to GitHub Actions. A commit status names only
// its creator, so that bot stands for the app. Any other status has no known app.
const ACTIONS_APP = 15368;
const ACTIONS_BOT = "github-actions[bot]";

function checkRun(run) {
  const text = [run.output?.title, run.output?.summary].join(" ");
  const done = run.status === "completed";
  return { name: run.name, result: run.conclusion, id: run.id, app: run.app?.id, text,
    cancelled: done && run.conclusion === "cancelled" && run.app?.slug === "github-actions",
    green: done && PASSED.has(run.conclusion), failed: done && run.conclusion === "failure" };
}

function statusCheck(status) {
  const actions = status.creator?.type === "Bot" && status.creator.login === ACTIONS_BOT;
  return { name: status.context, result: status.state, id: status.id, text: status.description || "",
    ...(actions && { app: ACTIONS_APP }),
    green: status.state === "success", failed: status.state === "failure" };
}

function latestRuns(data) {
  if (!Array.isArray(data?.check_runs) || data.total_count > data.check_runs.length) throw Error("Incomplete checks");
  const latest = new Map();
  for (const run of data.check_runs) {
    const key = JSON.stringify([run.name, run.app?.id]);
    if (!latest.has(key) || latest.get(key).id < run.id) latest.set(key, run);
  }
  return [...latest.values()].map(checkRun);
}

function requirements(state, rules, branch) {
  const classic = branch.protection?.required_status_checks || {};
  const names = new Set([...(state.required_checks || []), ...(classic.contexts || [])]);
  const pinned = [...(classic.checks || [])];
  for (const rule of rules) {
    if (rule.type !== "required_status_checks") continue;
    pinned.push(...rule.parameters.required_status_checks);
  }
  for (const check of pinned) names.add(check.context);
  return { names: [...names].sort(), pinned };
}

function missing(required, checks) {
  const present = new Set(checks.map(c => c.name));
  if (required.names.some(name => !name || !present.has(name))) return true;
  return required.pinned.some(entry => {
    const app = entry.integration_id ?? entry.app_id;
    return app > 0 && !checks.some(c => c.name === entry.context && c.app === app);
  });
}

function baseOnly(check) {
  return check.failed && /^(?:ai-review|risk-gate|evaluate pr governance)$/i.test(check.name) && BASE.test(check.text);
}

// A cancelled, optional governance job can accompany the workflow's actual
// risk-gate status. Only the update action may use that status in its place.
function updateSignals(red, required, latest, moved) {
  const risk = latest.get("risk-gate");
  const workflow = moved && risk?.creator?.login === ACTIONS_BOT && risk.state === "failure";
  const failures = red.filter(c => !(workflow && c.cancelled && c.name === "Evaluate PR governance"
    && !required.names.includes(c.name)));
  const outdated = failures.length > 0 && failures.every(baseOnly);
  const staleGate = workflow && /^R\d+: needs owner-approved$/i.test(risk.description)
    && failures.every(c => baseOnly(c) || (c.name === "risk-gate" && c.id === risk.id && c.failed));
  return { outdated, staleGate };
}

function extraReview(rule) {
  if (rule.type !== "pull_request") return false;
  const p = rule.parameters || {};
  return p.require_extra_approval_for_unattributed_changes === true || p.required_approving_review_count > 0;
}

async function fingerprint(checks, required, rules) {
  const ids = checks.map(c => JSON.stringify([c.name, c.app, c.id, c.result])).sort();
  const data = new TextEncoder().encode(JSON.stringify([ids, required, rules]));
  return hex(await crypto.subtle.digest("SHA-256", data));
}

export async function liveChecks(api, pr, state) {
  const head = pr.head.sha;
  const ref = encodeURIComponent(pr.base.ref);
  const [runs, statuses, rules, branch] = await Promise.all([
    api.get("commits/" + head + "/check-runs?per_page=100"),
    api.pages("commits/" + head + "/statuses"),
    api.pages("rules/branches/" + ref),
    api.get("branches/" + ref),
  ]);
  const tip = branch.commit?.sha;
  if (!/^[a-f0-9]{40}$/.test(tip) || branch.name !== pr.base.ref) return null;
  // /statuses is newest-first and, unlike the combined status, includes the creator.
  const latest = new Map();
  for (const status of statuses) if (!latest.has(status.context)) latest.set(status.context, status);
  const checks = [...latestRuns(runs), ...Array.from(latest.values(), statusCheck)];
  const required = requirements(state, rules, branch);
  if (checks.some(c => !c.name)) return null;
  const complete = !missing(required, checks);
  if (!complete && missing({
    names: required.names.filter(n => !APPROVAL.test(n)),
    pinned: required.pinned.filter(c => !APPROVAL.test(c.context)),
  }, checks)) return null;
  return summarize(checks, required, rules, latest, complete, tip, pr.base.sha);
}

async function summarize(checks, required, rules, latest, complete, tip, base) {
  const red = checks.filter(c => !c.green);
  return {
    green: complete && checks.length > 0 && !red.length,
    tip, ...(complete && updateSignals(red, required, latest, tip !== base)),
    ready: checks.some(c => c.green && !APPROVAL.test(c.name)) &&
      red.every(c => APPROVAL.test(c.name) && !BASE.test(c.text)),
    needsOwner: red.some(c => APPROVAL.test(c.name) && /owner-approved|owner approval/i.test(c.text)
      && !/or agent-approved/i.test(c.text)),
    clearing: latest.get("clearing-label"), review: rules.some(extraReview),
    fingerprint: await fingerprint(checks, required, rules),
  };
}
