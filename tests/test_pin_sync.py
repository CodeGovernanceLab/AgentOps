"""Offline tests for bin/agentops-pin-sync (no network, no credentials)."""
import base64
import importlib.machinery
import importlib.util
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
loader = importlib.machinery.SourceFileLoader("pin_sync", str(ROOT / "bin/agentops-pin-sync"))
spec = importlib.util.spec_from_loader("pin_sync", loader)
ps = importlib.util.module_from_spec(spec)
loader.exec_module(ps)

OLD_SHA = "04fe02d" + "0" * 33
NEW_SHA = "8d49ddf57b3cb9d9d7cadb0b6d939ccbcfa9deeb"


def b64_text(text: str, sha: str = "blob123") -> dict:
    return {"content": base64.b64encode(text.encode("utf-8")).decode("ascii"), "sha": sha}


class FakeClient:
    def __init__(self, routes, token="t"):
        self.routes = routes
        self.token = token
        self.writes = []

    def _lookup(self, path: str):
        return self.routes.get(path.split("?")[0])

    def call(self, method: str, path: str, body=None):
        clean = path.split("?")[0]
        if method == "GET":
            data = self._lookup(clean)
            return (200, data) if data is not None else (404, None)
        self.writes.append((method, clean, body))
        override = self.routes.get(("status", method, clean))
        if override is not None:
            return override, None
        if method == "POST" and clean.endswith("/pulls"):
            return 201, {"number": 42, "html_url": f"https://github.com{clean}/42"}
        if method == "POST" and clean.endswith("/issues"):
            return 201, {"number": 99}
        return 201, {}

    def get(self, path: str):
        return self._lookup(path)

    def pages(self, path: str, key=None):
        data = self._lookup(path)
        if key and isinstance(data, dict):
            val = data.get(key)
            return list(val) if isinstance(val, list) else None
        return list(data) if isinstance(data, list) else None


class PinSyncTests(unittest.TestCase):
    def test_telegram_alert_has_short_names_reasons_and_a_single_list(self):
        alerts = [{"repo": f"org/app{i}", "pins": [OLD_SHA], "note": "read-only audit"} for i in range(10)]
        alerts[1]["note"] = "throttled (max_prs=5 reached for this run)"
        alerts[2]["note"] = "auto-PR failed: open PR returned 422"
        text = ps.format_pin_alert(alerts, "zh")
        self.assertEqual(text.splitlines()[:6], [
            "⚠️ PrGovernance 版本落后", "10 个仓库尚未发起升级。", "",
            "· app0 仅检查，无写入权限", "· app1 本轮已达上限 (5)", "· app2 创建升级请求失败 (HTTP 422)",
        ])
        self.assertEqual(text.count("\n· "), 8)
        self.assertIn("\n另 2 个\n下一步：", text)
        self.assertNotIn(OLD_SHA[:7], text)
        self.assertNotIn("org/", text)
        self.assertIn("\n+2 more\nNext step: ", ps.format_pin_alert(alerts, "en"))


    def test_detects_stale_repo_and_opens_single_sha_upgrade_pr(self):
        wf_old = f"jobs:\n  eval:\n    steps:\n      - uses: CodeGovernanceLab/PrGovernance/pr-governance@{OLD_SHA}\n"
        wf_cur = f"jobs:\n  eval:\n    steps:\n      - uses: CodeGovernanceLab/PrGovernance/pr-governance@{NEW_SHA}\n"
        routes = {
            "/repos/CodeGovernanceLab/PrGovernance": {"default_branch": "main"},
            "/repos/CodeGovernanceLab/PrGovernance/commits/main": {"sha": NEW_SHA},
            "/orgs/CodeGovernanceLab/repos": [
                {"full_name": "CodeGovernanceLab/StaleRepo", "default_branch": "main", "archived": False},
                {"full_name": "CodeGovernanceLab/FreshRepo", "default_branch": "main", "archived": False},
                {"full_name": "CodeGovernanceLab/AlreadyOpenRepo", "default_branch": "main", "archived": False},
            ],
            "/repos/CodeGovernanceLab/StaleRepo/contents/.github/workflows": [
                {"type": "file", "name": "risk-gate.yml", "path": ".github/workflows/risk-gate.yml"},
            ],
            "/repos/CodeGovernanceLab/StaleRepo/contents/.github/workflows/risk-gate.yml": b64_text(wf_old, "sha-old"),
            "/repos/CodeGovernanceLab/StaleRepo/pulls": [],
            "/repos/CodeGovernanceLab/StaleRepo/git/ref/heads/main": {"object": {"sha": "a" * 40}},
            "/repos/CodeGovernanceLab/FreshRepo/contents/.github/workflows": [
                {"type": "file", "name": "risk-gate.yml", "path": ".github/workflows/risk-gate.yml"},
            ],
            "/repos/CodeGovernanceLab/FreshRepo/contents/.github/workflows/risk-gate.yml": b64_text(wf_cur, "sha-cur"),
            "/repos/CodeGovernanceLab/AlreadyOpenRepo/contents/.github/workflows": [
                {"type": "file", "name": "risk-gate.yml", "path": ".github/workflows/risk-gate.yml"},
            ],
            "/repos/CodeGovernanceLab/AlreadyOpenRepo/contents/.github/workflows/risk-gate.yml": b64_text(wf_old, "sha-old"),
            "/repos/CodeGovernanceLab/AlreadyOpenRepo/pulls": [
                {"number": 138, "state": "open", "title": f"ci(governance): pin PrGovernance to {NEW_SHA[:8]}", "head": {"ref": f"ci/pin-prgovernance-{NEW_SHA[:8]}"}},
            ],
        }
        clients = {}

        def make_client(tok):
            if tok not in clients:
                clients[tok] = FakeClient(routes, token=tok)
            return clients[tok]

        report = ps.run_audit(
            ["CodeGovernanceLab"],
            token_fn=lambda role, owner: f"{role}:{owner}",
            client_cls=make_client,
            out=lambda *_: None,
        )
        self.assertEqual(report["recommended_sha"], NEW_SHA)
        self.assertEqual(report["up_to_date"], ["CodeGovernanceLab/FreshRepo"])
        self.assertEqual(len(report["existing_pr"]), 1)
        self.assertEqual(report["existing_pr"][0]["repo"], "CodeGovernanceLab/AlreadyOpenRepo")
        self.assertEqual(len(report["opened_pr"]), 1)
        self.assertEqual(report["opened_pr"][0]["repo"], "CodeGovernanceLab/StaleRepo")
        self.assertEqual(report["alerts"], [])

        builder_writes = clients["builder:CodeGovernanceLab"].writes
        pr_posts = [w for w in builder_writes if w[0] == "POST" and w[1] == "/repos/CodeGovernanceLab/StaleRepo/pulls"]
        self.assertEqual(len(pr_posts), 1)
        self.assertEqual(pr_posts[0][2]["title"], f"ci(governance): pin PrGovernance to {NEW_SHA[:8]}")
        put_calls = [w for w in builder_writes if w[0] == "PUT"]
        self.assertEqual(len(put_calls), 1)
        decoded = base64.b64decode(put_calls[0][2]["content"]).decode("utf-8")
        self.assertEqual(decoded, wf_cur)
        # Comments mentioning PrGovernance@<sha> must never be rewritten (only `uses:` lines).
        comment_only = f"# pinned to CodeGovernanceLab/PrGovernance/pr-governance@{OLD_SHA}\n"
        self.assertEqual(ps.find_pins_in_text(comment_only), [])
        self.assertEqual(ps.rewrite_pins_in_text(comment_only, NEW_SHA), (comment_only, 0))

    def test_falls_back_to_deduplicated_alert_issue_when_builder_unavailable(self):
        wf_old = f"uses: CodeGovernanceLab/PrGovernance/pr-governance@{OLD_SHA}\n"
        routes = {
            "/repos/CodeGovernanceLab/PrGovernance": {"default_branch": "main"},
            "/repos/CodeGovernanceLab/PrGovernance/commits/main": {"sha": NEW_SHA},
            "/orgs/GdeiAssistant/repos": [
                {"full_name": "GdeiAssistant/GdeiAssistant-iOS", "default_branch": "main", "archived": False},
            ],
            "/repos/GdeiAssistant/GdeiAssistant-iOS/contents/.github/workflows": [
                {"type": "file", "name": "risk-gate.yml", "path": ".github/workflows/risk-gate.yml"},
            ],
            "/repos/GdeiAssistant/GdeiAssistant-iOS/contents/.github/workflows/risk-gate.yml": b64_text(wf_old),
            "/repos/GdeiAssistant/GdeiAssistant-iOS/pulls": [],
            "/repos/CodeGovernanceLab/AgentOps/issues": [],
        }
        clients = {}

        def make_client(tok):
            if tok not in clients:
                clients[tok] = FakeClient(routes, token=tok)
            return clients[tok]

        report = ps.run_audit(
            ["GdeiAssistant"],
            token_fn=lambda role, owner: f"{role}:{owner}" if role == "coordinator" else None,
            client_cls=make_client,
            alert_repo="CodeGovernanceLab/AgentOps",
            alert_token="alert-tok",
            owner_login="boss",
            out=lambda *_: None,
        )
        self.assertEqual(len(report["alerts"]), 1)
        self.assertEqual(report["alerts"][0]["repo"], "GdeiAssistant/GdeiAssistant-iOS")
        alert_writes = clients["alert-tok"].writes
        self.assertTrue(any(w[0] == "POST" and w[1] == "/repos/CodeGovernanceLab/AgentOps/issues" for w in alert_writes))

    def test_prefers_release_tag_installation_repos_and_throttles_max_prs(self):
        wf_old = f"uses: CodeGovernanceLab/PrGovernance/pr-governance@{OLD_SHA}\n"
        routes = {
            "/repos/CodeGovernanceLab/PrGovernance/releases/latest": {"tag_name": "v3.2.0"},
            "/repos/CodeGovernanceLab/PrGovernance/commits/v3.2.0": {"sha": NEW_SHA},
            "/installation/repositories": {
                "repositories": [
                    {"full_name": "Pigbibi/PrivateA", "owner": {"login": "Pigbibi"}, "default_branch": "main", "archived": False},
                    {"full_name": "Pigbibi/PrivateB", "owner": {"login": "Pigbibi"}, "default_branch": "main", "archived": False},
                ]
            },
            "/repos/Pigbibi/PrivateA/contents/.github/workflows": [
                {"type": "file", "name": "risk-gate.yml", "path": ".github/workflows/risk-gate.yml"},
            ],
            "/repos/Pigbibi/PrivateA/contents/.github/workflows/risk-gate.yml": b64_text(wf_old, "sha-a"),
            "/repos/Pigbibi/PrivateA/pulls": [],
            "/repos/Pigbibi/PrivateA/git/ref/heads/main": {"object": {"sha": "a" * 40}},
            "/repos/Pigbibi/PrivateB/contents/.github/workflows": [
                {"type": "file", "name": "risk-gate.yml", "path": ".github/workflows/risk-gate.yml"},
            ],
            "/repos/Pigbibi/PrivateB/contents/.github/workflows/risk-gate.yml": b64_text(wf_old, "sha-b"),
            "/repos/Pigbibi/PrivateB/pulls": [],
        }
        clients = {}

        def make_client(tok):
            if tok not in clients:
                clients[tok] = FakeClient(routes, token=tok)
            return clients[tok]

        report = ps.run_audit(
            ["Pigbibi"],
            token_fn=lambda role, owner: f"{role}:{owner}",
            client_cls=make_client,
            max_prs=1,
            out=lambda *_: None,
        )
        self.assertEqual(report["recommended_sha"], NEW_SHA)
        self.assertEqual(len(report["opened_pr"]), 1)
        self.assertEqual(len(report["alerts"]), 1)
        self.assertIn("throttled", report["alerts"][0]["note"])

    def test_redacts_private_repo_names_in_public_alert_issue(self):
        wf_old = f"uses: CodeGovernanceLab/PrGovernance/pr-governance@{OLD_SHA}\n"
        routes = {
            "/repos/CodeGovernanceLab/PrGovernance": {"default_branch": "main"},
            "/repos/CodeGovernanceLab/PrGovernance/commits/main": {"sha": NEW_SHA},
            "/orgs/ExampleOrg/repos": [
                {"full_name": "ExampleOrg/PublicRepo", "default_branch": "main", "archived": False, "private": False},
                {"full_name": "ExampleOrg/SecretInternalRepo", "default_branch": "main", "archived": False, "private": True},
            ],
            "/repos/ExampleOrg/PublicRepo/contents/.github/workflows": [
                {"type": "file", "name": "risk-gate.yml", "path": ".github/workflows/risk-gate.yml"},
            ],
            "/repos/ExampleOrg/PublicRepo/contents/.github/workflows/risk-gate.yml": b64_text(wf_old),
            "/repos/ExampleOrg/PublicRepo/pulls": [],
            "/repos/ExampleOrg/SecretInternalRepo/contents/.github/workflows": [
                {"type": "file", "name": "risk-gate.yml", "path": ".github/workflows/risk-gate.yml"},
            ],
            "/repos/ExampleOrg/SecretInternalRepo/contents/.github/workflows/risk-gate.yml": b64_text(wf_old),
            "/repos/ExampleOrg/SecretInternalRepo/pulls": [],
            "/repos/CodeGovernanceLab/AgentOps/issues": [],
        }
        clients = {}

        def make_client(tok):
            if tok not in clients:
                clients[tok] = FakeClient(routes, token=tok)
            return clients[tok]

        report = ps.run_audit(
            ["ExampleOrg"],
            token_fn=lambda role, owner: f"{role}:{owner}" if role == "coordinator" else None,
            client_cls=make_client,
            alert_repo="CodeGovernanceLab/AgentOps",
            alert_token="alert-tok",
            owner_login="boss",
            out=lambda *_: None,
        )
        self.assertEqual(len(report["alerts"]), 2)
        issue_posts = [w for w in clients["alert-tok"].writes if w[0] == "POST" and w[1] == "/repos/CodeGovernanceLab/AgentOps/issues"]
        self.assertEqual(len(issue_posts), 1)
        body = issue_posts[0][2]["body"]
        self.assertIn("ExampleOrg/PublicRepo", body)
        self.assertNotIn("SecretInternalRepo", body)
        self.assertIn("1 private repository(ies): details omitted from public issue", body)


if __name__ == "__main__":
    unittest.main()
