import { clip } from "./telegram_api.js";

const KIND = { update: "🔄", renew: "♻️", review: "🔎", manual: "✋", policy: "📋" };

export function prHeading({ repo, pr, title, summary, tier, kind }) {
  const badge = KIND[kind] || (tier === "YELLOW" ? "🟡 YELLOW ·" : "🔴 RED ·");
  const subject = String(title || "").trim() || summary || "PR #" + pr;
  return badge + " " + repo.split("/").pop() + " #" + pr + "\n" + clip(subject.replace(/\s+/g, " "), 70);
}

export function closedText(pr, locale = "en") {
  const zh = locale === "zh";
  if (pr?.merged || pr?.merged_at) return zh ? "✅ 已合并，无需操作" : "✅ Merged, nothing to do";
  if (pr?.state !== "closed") return "";
  if (zh) return "已关闭（未合并）";
  const reason = String(pr.state_reason || pr.close_reason || "without merging");
  return "Closed: " + reason.replace(/_/g, " ").replace(/\s+/g, " ").slice(0, 140);
}

export function withStatus(text, status, head) {
  const heading = text.split("\n").slice(0, 2).join("\n");
  return heading + "\n\n" + status + (head ? " · " + head.slice(0, 7) : "");
}

function labelChange(action, label, zh) {
  if (action === "unlabeled") {
    if (["do-not-merge/hold", "owner-approved"].includes(label)) return zh ? "已打开，等待检查" : "Open, awaiting checks";
  } else if (label === "do-not-merge/hold") return zh ? "已暂缓" : "On hold";
  else if (label === "owner-approved") return zh ? "已标记批准，等待检查" : "Marked owner-approved, awaiting checks";
}

export function prChange(payload, locale = "en") {
  const pr = payload.pull_request;
  if (!pr?.number) return null;
  const zh = locale === "zh";
  const label = payload.label?.name;
  let status;
  switch (payload.action) {
    case "closed": status = closedText({ ...pr, state: "closed" }, locale); break;
    case "reopened": status = zh ? "已重新打开，等待新检查" : "Reopened, wait for fresh checks"; break;
    case "synchronize": {
      const sha = pr.head?.sha?.slice(0, 7) || "";
      status = zh ? "已更新到 " + sha + "，请看新提交" : "Updated to " + sha + ", review the new head";
      break;
    }
    case "converted_to_draft": status = zh ? "草稿，无需操作" : "Draft, no action needed"; break;
    case "labeled":
    case "unlabeled": status = labelChange(payload.action, label, zh); break;
  }
  return status && { key: payload.repository.full_name + "#" + pr.number, status,
    head: pr.head?.sha, label, action: payload.action };
}
