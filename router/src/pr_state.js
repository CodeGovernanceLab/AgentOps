export function closedText(pr) {
  if (pr?.merged || pr?.merged_at) return "✅ Merged, nothing to do";
  if (pr?.state !== "closed") return "";
  const reason = String(pr.state_reason || pr.close_reason || "without merging");
  return "Closed: " + reason.replace(/_/g, " ").replace(/\s+/g, " ").slice(0, 140);
}

export function withStatus(text, status) {
  return [...text.split("\n").slice(0, 2), status].join("\n");
}

function labelChange(action, label) {
  if (action === "unlabeled") {
    if (["do-not-merge/hold", "owner-approved"].includes(label)) return "Open, awaiting checks";
  } else if (label === "do-not-merge/hold") return "On hold";
  else if (label === "owner-approved") return "Marked owner-approved, awaiting checks";
}

export function prChange(payload) {
  const pr = payload.pull_request;
  if (!pr?.number) return null;
  const label = payload.label?.name;
  let status;
  switch (payload.action) {
    case "closed": status = closedText({ ...pr, state: "closed" }); break;
    case "reopened": status = "Reopened, wait for fresh checks"; break;
    case "synchronize": status = "Updated to " + pr.head?.sha?.slice(0, 7) + ", review the new head"; break;
    case "converted_to_draft": status = "Draft, no action needed"; break;
    case "labeled":
    case "unlabeled": status = labelChange(payload.action, label); break;
  }
  return status && { key: payload.repository.full_name + "#" + pr.number, status,
    head: pr.head?.sha, label, action: payload.action };
}
