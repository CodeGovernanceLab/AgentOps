import { closedText } from "./pr_state.js";
import { batchStoreClient } from "./batch_store.js";
import { eligible, inspectOwnerPr, ownerApi, SHA, trustedComment } from "./owner_evidence.js";
import { publishOwnerCard, reserveDecision } from "./owner_cards.js";
import { decisionCard, parseDecisionMeta, resolveLocale } from "./telegram.js";

function commentTarget(env, p) {
  if (!["created", "edited"].includes(p.action) || !p.issue?.pull_request || !trustedComment(env, p.comment)) return [];
  const body = String(p.comment.body || "");
  if (body.startsWith("<!-- agentops-state ")) return [{ pr: p.issue.number }];
  const meta = parseDecisionMeta(body);
  if (meta?.repo !== p.repository.full_name || meta.pr !== p.issue.number) return [];
  return [{ pr: meta.pr, head: meta.head_sha }];
}

function eventTargets(env, event, p) {
  if (event === "issue_comment") return commentTarget(env, p);
  if (event === "pull_request") {
    if (!["synchronize", "reopened", "ready_for_review", "labeled", "unlabeled"].includes(p.action)) return [];
    return [{ pr: p.pull_request?.number, head: p.pull_request?.head?.sha }];
  }
  if (event === "check_suite" && p.action === "completed") {
    return (p.check_suite?.pull_requests || []).map(pr => ({ pr: pr.number, head: p.check_suite.head_sha }));
  }
  return [];
}

async function targets(api, env, event, p) {
  if (event === "check_suite" && p.action === "completed" && !p.check_suite?.pull_requests?.length) {
    const suite = p.check_suite;
    if (!suite?.head_branch || suite.head_branch === p.repository.default_branch) return [];
    return associated(api, suite.head_sha);
  }
  if (event !== "status") return eventTargets(env, event, p);
  if (!SHA.test(p.sha) || !["success", "failure"].includes(p.state)) return [];
  if (p.state === "failure" && !["risk-gate", "ai-review", "clearing-label"].includes(p.context)) return [];
  return associated(api, p.sha);
}

async function associated(api, head) {
  if (!SHA.test(head)) return [];
  const prs = await api.get("commits/" + head + "/pulls");
  return prs.filter(pr => pr.state === "open" && pr.head?.sha === head).map(pr => ({ pr: pr.number, head }));
}

function newDecision(item, env) {
  const { repo, pr, head, title, deploy, tier } = item;
  const locale = resolveLocale(env.TELEGRAM_LOCALE);
  return decisionCard({
    repo, pr, tier, locale, title, interactive: true, canApprove: true, isPr: true,
    url: "https://github.com/" + repo + "/pull/" + pr, meta: { repo, pr, head_sha: head, deploy },
    reason: locale === "zh" ? "提交已变，需重新核对差异" : "Head changed. Review the new diff.",
  });
}

function logSkip(reason, target, event) {
  const head = String(target.head || "").slice(0, 7) || "-";
  console.info(`owner_notify_skip event=${event} repo=${target.repo} pr=${target.pr} head=${head} reason=${reason}`);
}

// Returns undefined when a send was tried and did not work: the same route retries it, and
// the caller must not send a second kind of card for the same event.
async function deliverOnce(env, card, deliver, fetchImpl, event) {
  const delivery = await reserveDecision(env, card.meta, card.heading, fetchImpl);
  if (!delivery) {
    logSkip("deduped", { repo: card.meta.repo, pr: card.meta.pr, head: card.meta.head_sha }, event);
    return true;
  }
  const sent = await deliver(env, card, card.locale, true);
  if (sent === null) {
    logSkip("unknown_receipt", { repo: card.meta.repo, pr: card.meta.pr, head: card.meta.head_sha }, event);
    return undefined; // Unknown receipt. Keep only the short sending reservation.
  }
  await delivery.finish(sent ? "sent" : "release");
  return sent || undefined;
}

function enabled(env, repo) {
  if (!env.APPROVAL_BATCH_STORE || !env.TELEGRAM_OWNER_USER_ID || !env.TELEGRAM_WEBHOOK_SECRET) return false;
  if (!env.TELEGRAM_BOT_TOKEN || !env.TELEGRAM_CHAT_ID || !/^[\w.-]+\/[\w.-]+$/.test(repo)) return false;
  return String(env.ALLOWED_OWNERS || "").toLowerCase().split(/[\s,]+/).includes(repo.split("/")[0].toLowerCase());
}

async function notifyTarget(env, api, target, card, deliver, fetchImpl, event) {
  if (!Number.isSafeInteger(target.pr) || target.pr < 1) return null;
  const live = await api.get("pulls/" + target.pr);
  if (card) card.live = live; // The single-card fallback can reuse this read.
  if (closedText(live)) { logSkip("closed", target, event); return false; }
  if (card?.canApprove && !live.labels.some(l => l.name === "owner-approved")) {
    if (live.state !== "open" || live.head?.sha !== target.head || live.draft) {
      logSkip(live.draft ? "draft" : live.head?.sha !== target.head ? "head_mismatch" : "not_open", target, event);
      return false;
    }
    if (live.labels.some(l => l.name === "do-not-merge/hold")) { logSkip("hold", target, event); return false; }
    return deliverOnce(env, card, deliver, fetchImpl, event);
  }
  if (!eligible(live, target)) { logSkip("ineligible", target, event); return false; }
  const key = target.repo + "#" + target.pr;
  const { changed, retryReview } = await batchStoreClient(env).call("owner", { op: "changed", key, head: live.head.sha });
  const item = await inspectOwnerPr(env, api, { ...target, live, changed, retryReview });
  if (!item) { logSkip("no_action", { ...target, head: live.head.sha }, event); return false; }
  if (item.kind === "decision") return deliverOnce(env, newDecision(item, env), deliver, fetchImpl, event);
  const published = await publishOwnerCard(env, item, fetchImpl);
  if (!published) logSkip("deduped", item, event);
  return true;
}

// Signed events are wakeups only. Read current PR, Coordinator evidence and CI
// even for edited state comments. _head and ai_head are not delivery receipts.
export async function routeOwnerEvents(event, p, env, card, deliver, fetchImpl = fetch) {
  const repo = p.repository?.full_name;
  if (!enabled(env, repo)) return null;
  const api = ownerApi(env, repo, fetchImpl);
  if (!api) return null;
  const list = await targets(api, env, event, p);
  if (!list.length) return null;
  let sent = false, failed = false;
  for (const target of list) {
    const handled = await notifyTarget(env, api, { repo, ...target }, card, deliver, fetchImpl, event);
    sent ||= Boolean(handled);
    failed ||= handled === undefined;
  }
  if (!sent && card && !card.canApprove) return null;
  return sent || (failed ? undefined : false);
}
