import { sameSnapshot } from "./owner_store.js";
import { eligible, inspectOwnerPr, mergeAllowed, ownerApi } from "./owner_evidence.js";
import { displayLine } from "./telegram_api.js";

function refusal(res, prefix = "❌ ") {
  const detail = res.data?.errors?.find?.(e => e?.message)?.message;
  const message = detail || res.data?.message || "GitHub HTTP " + res.status;
  return prefix + (displayLine(message) || "GitHub HTTP " + res.status);
}

function unchangedPr(pr, card, approved) {
  if (!eligible(pr, card) || pr.base.sha !== card.base || pr.base.ref !== card.ref) return false;
  if (card.kind === "update" && !["blocked", "behind"].includes(pr.mergeable_state)) return false;
  const labels = pr.labels.map(l => l.name.toLowerCase()).sort();
  if (approved) return labels.includes("owner-approved") && labels.join("\n") === card.labels;
  return !labels.includes("owner-approved");
}

async function update(api, card, zh) {
  const res = await api.call("PUT", "pulls/" + card.pr + "/update-branch", { expected_head_sha: card.head });
  const denied = /permission to update head repository/i;
  const permissionError = denied.test(res.data?.message) || res.data?.errors?.some?.(e => denied.test(e?.message));
  if (res.status === 403 || (res.status === 422 && permissionError)) {
    return {
      updateOnGitHub: true,
      text: zh ? "❌ 无权自动更新\n下一步：在 GitHub 点 Update branch" : "❌ Cannot update automatically\nNext step: Use Update branch on GitHub",
    };
  }
  if (!res.ok) return { text: refusal(res) };
  return { ok: true, text: zh ? "🔄 已请求更新，等待重新检查" : "🔄 Update requested. Waiting for checks." };
}

function validReview(env, data, head) {
  const owner = env.OWNER_LOGIN || env.AGENTOPS_OWNER_LOGIN;
  return data?.state === "APPROVED" && data.commit_id === head &&
    data.user?.login?.toLowerCase() === owner.toLowerCase();
}

function mergeStopped(pr, zh) {
  const state = /^[a-z_]{1,32}$/.test(pr.mergeable_state || "") ? pr.mergeable_state : "unknown";
  const reasons = { blocked: "合并受阻", behind: "分支落后", dirty: "存在冲突", unknown: "状态未知" };
  return { text: zh ? "⚠️ 已审核，未合并\n原因：" + (reasons[state] || state) : "⚠️ Reviewed. Merge stopped\nReason: " + state };
}

async function mergeAfterReview(env, api, card, zh) {
  const path = "pulls/" + card.pr;
  const live = await api.get(path);
  if (!mergeAllowed(live)) return mergeStopped(live, zh);
  const fresh = await inspectOwnerPr(env, api, { ...card, live }, true);
  const changed = { text: zh ? "⚠️ 已审核，状态有变，未合并" : "⚠️ Reviewed. State changed, merge stopped." };
  if (!sameSnapshot(card, fresh)) return changed;
  // GitHub can block the merge again while we are reading checks and labels.
  const latest = await api.get(path);
  if (!mergeAllowed(latest)) return mergeStopped(latest, zh);
  if (!unchangedPr(latest, card, true)) return changed;
  const res = await api.call("PUT", path + "/merge", { merge_method: "squash", sha: card.head });
  if (!res.ok || res.data?.merged !== true) {
    return { text: refusal(res, zh ? "❌ 已审核，合并失败\n原因：" : "❌ Reviewed, merge failed\nReason: ") };
  }
  return { ok: true, text: zh ? "✅ 已审核并合并" : "✅ Reviewed and merged" };
}

async function reviewAndMerge(env, api, card, zh) {
  const path = "pulls/" + card.pr;
  const review = await api.call("POST", path + "/reviews", { event: "APPROVE", commit_id: card.head });
  if (!review.ok) return { text: refusal(review) };
  if (!validReview(env, review.data, card.head)) {
    return { text: zh ? "❌ 未确认审核结果，未合并" : "❌ Review unverified. Merge stopped." };
  }
  const result = await mergeAfterReview(env, api, card, zh).catch(() => ({
    text: zh ? "⚠️ 已审核，无法确认合并结果" : "⚠️ Reviewed. Merge result unavailable.",
  }));
  return { ...result, reviewed: true };
}

// A repeated labels POST is a no-op. Only the dedicated, explicitly confirmed
// renewal may replace the stale Owner event. Never use this path in a batch.
async function renew(api, card, zh) {
  const path = "issues/" + card.pr + "/labels";
  const removed = await api.call("DELETE", path + "/owner-approved");
  if (!removed.ok) return { text: refusal(removed) };
  if (!unchangedPr(await api.get("pulls/" + card.pr), card, false)) {
    return { text: zh ? "⚠️ 状态已变，未重新批准" : "⚠️ State changed. Approval not renewed." };
  }
  const added = await api.call("POST", path, { labels: ["owner-approved"] });
  if (!added.ok) return { text: refusal(added) };
  return { ok: true, text: zh ? "✅ 已重新批准，等待检查" : "✅ Approval renewed. Waiting for checks." };
}

export async function executeOwnerAction(env, card, fetchImpl, zh) {
  const api = ownerApi(env, card.repo, fetchImpl);
  const live = api && await inspectOwnerPr(env, api, card);
  // A failed file lookup must block the callback without changing delivery deduplication.
  if (!sameSnapshot(card, live) || card.changesWorkflow || live.changesWorkflow ||
    !unchangedPr(await api.get("pulls/" + card.pr), card, true)) {
    return { text: zh ? "⚠️ PR、检查或批准已变，已停止" : "⚠️ PR, checks or approval changed. Stopped." };
  }
  if (card.kind === "update") return update(api, card, zh);
  if (card.kind === "renew") return renew(api, card, zh);
  return reviewAndMerge(env, api, card, zh);
}
