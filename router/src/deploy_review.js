import { ghPat, resolveOwnerPat } from "./telegram_api.js";
import { FAILED, finished } from "./deploy_lookup.js";

function apiError(status) {
  return { text: `GitHub API error (${status})`, alert: true };
}

export function stale(locale) {
  return { text: locale === "zh" ? "此部署已不再等待审批" : "Deployment no longer waiting" };
}

function runFinalState(run) {
  const conclusion = String(run?.conclusion || "").toLowerCase();
  if (conclusion === "success") return "success";
  if (FAILED.has(conclusion)) return "failure";
  return "cancelled";
}

function validateRun(run, card, { locale, headRef }) {
  if (finished(run)) return { error: stale(locale), resolvedState: runFinalState(run) };
  if (card && run.run_attempt && card.attempt !== run.run_attempt) return { error: stale(locale), resolvedState: "resolved" };
  const head = String(run.head_sha || "").toLowerCase();
  if (!/^[0-9a-f]{40}$/.test(head) || !head.startsWith(headRef)) {
    return { error: { text: locale === "zh" ? "部署提交已变更" : "Deployment head changed" } };
  }
  return null;
}

// Check the live run and pending environment on every tap, including confirmation.
// Only the uppercase, signed second step may write to GitHub.
export async function checkAndReview(env, args, card, fetchImpl) {
  const { repo, runId, envId, op, locale } = args;
  const pat = resolveOwnerPat(env, repo);
  if (!pat) return { error: { text: "OWNER_APPROVAL_PAT is not configured", alert: true } };
  const path = `/repos/${repo}/actions/runs/${runId}`;
  const run = await ghPat(fetchImpl, "GET", path, pat, undefined, "deploy_get_run");
  if (!run.ok || !run.data) return { error: apiError(run.status) };
  const issue = validateRun(run.data, card, args);
  if (issue) return issue;
  const pendingPath = path + "/pending_deployments";
  const pending = await ghPat(fetchImpl, "GET", pendingPath, pat, undefined, "deploy_get_pending_deployments");
  if (!pending.ok || !Array.isArray(pending.data)) return { error: apiError(pending.status) };
  const match = pending.data.find(d => Number(d?.environment?.id) === envId);
  if (!match) return { error: stale(locale), resolvedState: "resolved" };
  if (op === "A" || op === "R") {
    const error = await submitReview(fetchImpl, pendingPath, pat, args);
    if (error) return error;
  }
  return { head: run.data.head_sha, envName: match.environment.name, attempt: run.data.run_attempt || 1 };
}

async function submitReview(fetchImpl, path, pat, { op, envId, headRef, locale }) {
  const approve = op === "A";
  const body = {
    environment_ids: [envId], state: approve ? "approved" : "rejected",
    comment: `${approve ? "Approved" : "Rejected"} via Telegram by Owner (head ${headRef.slice(0, 7)})`,
  };
  const result = await ghPat(fetchImpl, "POST", path, pat, body, "deploy_review_pending_deployments");
  if (result.ok) return null;
  if ([409, 422].includes(result.status)) return { error: stale(locale), resolvedState: "resolved" };
  return { error: apiError(result.status) };
}
