"""Report successful Builder workflow toggles to the notification router."""
import re


def _ops_note(issue, builder, workflow_pattern):
    user = issue.get("user") or {}
    if user.get("type") != "Bot" or user.get("login") != f"{builder}[bot]":
        return ""
    body = workflow_pattern.sub("", issue.get("body") or "")
    body = re.sub(r"<!--.*?-->", "", body, flags=re.S)
    for line in body.splitlines():
        note = re.sub(r"^(?:agentops-)?(?:note|reason|备注)[:：]\s*", "", line.strip(), flags=re.I)
        if note and not note.lower().startswith("agentops-"):
            return note[:200]
    return ""


class OpsNotice:
    """Collect successful toggles for one issue, retaining direct alerts for unexpected disables."""

    def __init__(self, coordinator, repo, issue, workflow_pattern):
        self.coordinator = coordinator
        self.repo = repo
        self.issue = issue
        self.note = _ops_note(issue, coordinator.builder, workflow_pattern)
        self.toggles = []

    def record(self, action, workflow):
        if self.note:
            self.toggles.append([action, workflow])
        elif action == "disable":
            self.coordinator._notify_ops_disable(self.repo, self.issue["number"], workflow, self.issue)

    def post(self, gh, lines, dump_state):
        n = self.issue["number"]
        body = "Autoland:\n" + "\n".join(lines)
        if self.toggles:
            marker = dump_state({"note": self.note, "toggles": self.toggles})
            body += f"\n<!-- agentops-ops {marker} -->"
        posted = False
        try:
            path = f"/repos/{self.repo}/issues/{n}/comments"
            status, _ = self.coordinator.act(gh, "POST", path, {"body": body})
            posted = status < 300
        finally:
            # Without a receipt the router cannot batch the disable.
            if not posted:
                for action, workflow in self.toggles:
                    if action == "disable":
                        self.coordinator._notify_ops_disable(self.repo, n, workflow, self.issue)
