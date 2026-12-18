import { gh, installationTokenForRepo } from "./github.js";
import { resolveOwnerPat } from "./telegram_api.js";
import { buildDeployApprovalCardPayload } from "./deploy_card.js";

function pendingDeploymentIncludesOwner(entry, ownerLogin) {
  const want = String(ownerLogin || "").trim().toLowerCase();
  if (!want || !entry || typeof entry !== "object") return false;
  const reviewers = Array.isArray(entry.reviewers) ? entry.reviewers : [];
  return reviewers.some((r) => {
    if (!r || typeof r !== "object") return false;
    const type = String(r.type || "").toLowerCase();
    const login = String(r.reviewer?.login || "").trim().toLowerCase();
    return (!type || type === "user") && login === want;
  });
}

async function readToken(env, repo, fetchImpl) {
  if (env.COORDINATOR_APP_ID && env.COORDINATOR_PRIVATE_KEY) {
    try {
      const permissions = { actions: "read", contents: "read", pull_requests: "read" };
      const { token } = await installationTokenForRepo(env, repo, permissions, fetchImpl);
      if (token) return token;
    } catch {
      console.warn("deploy approval installation token failed");
    }
  }
  return resolveOwnerPat(env, repo);
}

async function comparedNumbers(get, run, branch, head) {
  if (!run.workflow_id || !branch) return [];
  const history = await get(`actions/workflows/${run.workflow_id}/runs?branch=${encodeURIComponent(branch)}&status=success&per_page=5`);
  const prev = history.workflow_runs.find(r => /^[0-9a-f]{40}$/i.test(r.head_sha) && r.head_sha.toLowerCase() !== head);
  if (!prev) return [];
  const comparison = await get(`compare/${prev.head_sha}...${head}`);
  return comparison.commits.map(c => {
    const subject = String(c.commit?.message || "").split(/\r?\n/)[0];
    return Number(subject.match(/\(#(\d+)\)/)?.[1]);
  });
}

async function mergedPrs(get, run, branch, head) {
  const linked = await get(`commits/${head}/pulls`).catch(() => []);
  const numbers = new Set(await comparedNumbers(get, run, branch, head).catch(() => []));
  for (const pr of Array.isArray(linked) ? linked : []) {
    if (pr?.merged_at || pr?.state === "closed") numbers.add(Number(pr.number));
  }
  return [...numbers].filter(Number.isSafeInteger).sort((a, b) => b - a).map(number => ({ number }));
}

export function allowedDeployment(env, repo, runId) {
  if (!/^[\w.-]+\/[\w.-]+$/.test(repo) || !Number.isSafeInteger(runId) || runId < 1) return false;
  return String(env.ALLOWED_OWNERS || "").toLowerCase().split(/[\s,]+/).includes(repo.split("/")[0].toLowerCase());
}

export function finished(run) {
  return !run || ["completed", "cancelled"].includes(String(run.status).toLowerCase())
    || String(run.conclusion).toLowerCase() === "cancelled";
}

// Resolve every pending environment for this Owner. Only delivery claims a message ID.
export async function pendingCards(env, target, fetchImpl = fetch, locale = env.TELEGRAM_LOCALE) {
  const { repo, runId, job, defaultBranch } = target;
  const owner = env.OWNER_LOGIN || env.AGENTOPS_OWNER_LOGIN;
  if (!owner || !allowedDeployment(env, repo, runId)) return [];
  const token = await readToken(env, repo, fetchImpl);
  if (!token) return [];
  const get = path => gh(fetchImpl, "GET", `/repos/${repo}/${path}`, token);
  const run = await get(`actions/runs/${runId}`);
  if (finished(run)) return [];
  const headSha = String(run.head_sha || job.head_sha || "").trim().toLowerCase();
  if (!/^[0-9a-f]{40}$/.test(headSha)) return [];
  const pending = await get(`actions/runs/${runId}/pending_deployments`);
  const mine = pending.filter(p => p?.environment?.name && pendingDeploymentIncludesOwner(p, owner));
  if (!mine.length) return [];
  const branch = run.head_branch || job.head_branch || defaultBranch || "main";
  const prs = await mergedPrs(get, run, branch, headSha);
  return mine.map(({ environment }) => buildDeployApprovalCardPayload({
    repo, runId, headSha, envId: environment.id, envName: environment.name, mergedPrs: prs,
  }, locale)).filter(Boolean).map(card => ({ ...card, attempt: run.run_attempt || 1 }));
}

export function waitingTarget(p) {
  const job = p.workflow_job;
  return {
    repo: p.repository?.full_name, runId: Number(job?.run_id), defaultBranch: p.repository?.default_branch,
    job: { head_sha: job?.head_sha, head_branch: job?.head_branch },
  };
}

export async function resolveDeploymentApprovalAlert(env, p, fetchImpl = fetch, locale = "en") {
  if (p?.action !== "waiting") return null;
  const cards = await pendingCards(env, waitingTarget(p), fetchImpl, locale);
  return cards[0] || null;
}

export const FAILED = new Set(["failure", "timed_out", "startup_failure", "action_required"]);

export async function pendingEnvIds(env, { repo, runId }, fetchImpl) {
  const token = await readToken(env, repo, fetchImpl);
  if (!token) return null;
  const pending = await gh(fetchImpl, "GET", `/repos/${repo}/actions/runs/${runId}/pending_deployments`, token);
  if (!Array.isArray(pending)) return null;
  return new Set(pending.map(p => Number(p?.environment?.id)).filter(n => Number.isSafeInteger(n) && n > 0));
}

export async function failedJob(env, { repo, runId, attempt }, fetchImpl) {
  const token = await readToken(env, repo, fetchImpl);
  if (!token) return "";
  const path = `/repos/${repo}/actions/runs/${runId}/attempts/${attempt}/jobs?per_page=100`;
  const data = await gh(fetchImpl, "GET", path, token);
  return data.jobs.find(job => FAILED.has(job.conclusion))?.name || "";
}
