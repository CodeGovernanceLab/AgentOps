import { batchStoreClient } from "./batch_store.js";
import { deployTarget, verifyDeployCallback } from "./deploy_card.js";
import { allowedDeployment, FAILED, waitingTarget } from "./deploy_lookup.js";
import { reviewDeployment } from "./deploy_store.js";
import { expiredAsCancel, restoredText } from "./expired_confirm.js";

function runStore(env, { repo, runId }) {
  return batchStoreClient(env, `deploy:${repo.toLowerCase()}#${runId}`);
}

function deploymentEvent(event, p) {
  if (event === "workflow_job" && p.action === "waiting") {
    return { type: "waiting", ...waitingTarget(p) };
  }
  if (event === "workflow_job" && p.action === "in_progress") {
    const job = p.workflow_job;
    return {
      type: "in_progress", repo: p.repository?.full_name,
      runId: Number(job?.run_id), attempt: job?.run_attempt,
    };
  }
  if (p.action !== "completed") return null;
  const job = event === "workflow_job";
  const data = p[event];
  if (!data?.conclusion || (job && !FAILED.has(data.conclusion))) return null;
  return {
    type: job ? "failed_job" : "completed", repo: p.repository?.full_name,
    runId: Number(job ? data.run_id : data.id), attempt: data.run_attempt,
    conclusion: data.conclusion, jobName: job ? data.name : undefined,
  };
}

export async function routeDeploymentEvent(event, p, env) {
  if (!["workflow_run", "workflow_job"].includes(event)) return false;
  if (!env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID) return false;
  const args = deploymentEvent(event, p);
  if (!args || !allowedDeployment(env, args.repo, args.runId)) return false;
  const store = runStore(env, args);
  if (!store) {
    if (args.type === "waiting") throw new Error("Deployment card store unavailable");
    return false;
  }
  return store.call("deployment", args);
}

// The shared Telegram handler has authenticated the secret header, chat and Owner.
export async function handleDeployCallback({ cb, env, fetchImpl, nowSec, secret, locale, owners, answer, t }) {
  const ok = () => new Response("ok\n", { status: 200 });
  const target = deployTarget(cb.message);
  if (!target) {
    await answer(t.errBadToken, true);
    return ok();
  }
  if (!owners.includes(target.repo.split("/")[0].toLowerCase())) {
    await answer(t.errUnauthorized, true);
    return new Response("forbidden\n", { status: 403 });
  }
  const token = await verifyDeployCallback(secret, cb.data, target.repo, target.runId, nowSec);
  const verified = expiredAsCancel(token, nowSec) || token;
  if (!verified.ok) {
    const expired = locale === "zh" ? "按钮已过期" : "Button expired";
    await answer(verified.error === "expired" ? expired : t.errBadToken, verified.error !== "expired");
    return ok();
  }
  const args = {
    type: "review", ...target, ...verified, nowSec, locale, messageId: cb.message.message_id,
    legacy: cb.message.text?.includes("[DEPLOY]"),
  };
  const store = runStore(env, target);
  const result = store
    ? await store.call("deployment", args)
    : await reviewDeployment(null, env, args, fetchImpl);
  // A refused or stale card was not redrawn, so its own reason is shown.
  const restored = Boolean(verified.restored && result.published);
  await answer(restored ? restoredText(locale) : result.text, restored || result.alert);
  return ok();
}
