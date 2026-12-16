"""Format Telegram alerts and report successful workflow toggles to the router."""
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


def format_disable_alert(repo, number, workflow, actor, url, zh):
    name = repo.split("/")[-1]
    actor = actor.replace("[bot]", "（机器人）" if zh else " (bot)")
    return (
        f"⚠️ 工作流已停用 · {name}\n\n"
        f"工作流：{workflow}\n申请人：{actor} (#{number})\n{url}"
        if zh else
        f"⚠️ Workflow disabled · {name}\n\n"
        f"Workflow: {workflow}\nRequested by: {actor} (#{number})\n{url}"
    )


def _audit_reason(flag: str, zh: bool) -> str:
    reason = re.sub(r"^(?:rule-classifier|.*? \[blocker\]):\s*", "", flag)
    if zh and flag.startswith("rule-classifier:"):
        rules = (
            (r"changes the coordinator itself", "修改了自动合并程序"),
            (r"merging this repository deploys|production deploy", "涉及生产部署"),
            (r"changes owner paths|protected red path", "修改了受保护文件"),
            (r"live switch|trading limit|risk tier|approval/frozen", "涉及交易或审批限制"),
            (r"secrets/IAM", "涉及密钥或权限"),
            (r"loosens|deletes or renames", "可能放宽或移除保护措施"),
            (r"uncertain", "风险分级不明确"),
            (r"workflow", "工作流需要人工复核"),
            (r"governance", "修改了治理规则"),
        )
        labels = [label for pattern, label in rules if re.search(pattern, reason, re.I)]
        if labels:
            return "、".join(labels[:2])
    reason = re.sub(r"https?://\S+|\b(?!\d{7,12}\b)[0-9a-f]{7,40}\b", "", reason, flags=re.I)
    reason = " ".join(reason.split())
    return reason[:47] + "…" if len(reason) > 48 else reason


def format_audit_telegram(flagged: list[dict], locale: str) -> str:
    zh = locale.strip().lower().startswith("zh")
    lines = [
        "⚠️ 月度抽查发现疑似高风险变更" if zh else "⚠️ Monthly audit findings",
        f"{len(flagged)} 个自动批准的 PR 可能需要人工审批。" if zh
        else f"Potential high-risk PRs approved automatically: {len(flagged)}.",
        "",
    ]
    tiers = {"YELLOW": "原为中风险", "GREEN": "原为低风险"} if zh else {}
    for item in flagged[:8]:
        reasons = [_audit_reason(flag, zh) for flag in item["flags"][:2]]
        tier = tiers.get(item["tier"], item["tier"])
        lines.append(f"· {item['repo'].split('/')[-1]} #{item['number']} {tier} · {' / '.join(reasons)}")
    if len(flagged) > 8:
        lines.append(f"另 {len(flagged) - 8} 个" if zh else f"+{len(flagged) - 8} more")
    lines.append("下一步：查看月度报告，复核风险分级" if zh else "Next step: Check risk levels in the audit report")
    return "\n".join(lines)
