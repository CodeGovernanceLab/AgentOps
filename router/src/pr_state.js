export function closedText(pr) {
  if (pr?.merged || pr?.merged_at) return "✅ Merged, nothing to do";
  if (pr?.state !== "closed") return "";
  const reason = String(pr.state_reason || pr.close_reason || "without merging");
  return "Closed: " + reason.replace(/_/g, " ").replace(/\s+/g, " ").slice(0, 140);
}

export function withStatus(text, status) {
  return [...text.split("\n").slice(0, 2), status].join("\n");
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
      if (label === "do-not-merge/hold") status = "On hold";
      if (label === "owner-approved") status = "Marked owner-approved, awaiting checks";
      break;
    case "unlabeled":
      if (["do-not-merge/hold", "owner-approved"].includes(label)) status = "Open, awaiting checks";
      break;
  }
  return status && { key: payload.repository.full_name + "#" + pr.number, status,
    head: pr.head?.sha, action: payload.action };
}
