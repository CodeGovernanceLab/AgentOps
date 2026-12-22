"""Opt-in rules that narrow what needs the Owner, and deleted data, which always does."""
from __future__ import annotations

import unittest

from gates.notification_tier import analyze_policy_json_change, classify_pr_tier
from gates.owner_scope import opt_ins

OLD, NEW = "1" * 40, "2" * 40
OPTED_IN = {"auto_pins": True, "auto_code_paths": ["src", "app/src"]}


def changed(name, *added, removed=(), status="modified", at=1):
    patch = "\n".join([f"@@ -{at},1 +{at},1 @@", *("-" + line for line in removed), *("+" + line for line in added)])
    return {"filename": name, "status": status, "additions": len(added), "deletions": len(removed), "patch": patch}


def pin(name=".github/workflows/deploy-site.yml", action="CodeGovernanceLab/CloudDeployKit/.github/workflows/x.yml"):
    line = f"    uses: {action}@"
    head = f"on: push\njobs:\n  deploy:\n{line}{NEW}\n    secrets: inherit\n    environment: production\n"
    return changed(name, line + NEW, removed=[line + OLD], at=4), {name: head}


class OwnerScopeTests(unittest.TestCase):
    def tier(self, *files, pol=OPTED_IN, repo="acme/app", heads=None, verified=True):
        return classify_pr_tier(
            repo=repo, pr={"changed_files": len(files)}, pr_files=list(files), pol=dict(pol),
            head_contents=heads or {}, base_contents=heads or {},
            verify_sha_targets_fn=lambda _pairs: (verified, "checked"),
        )["tier"]

    def test_trusted_pin_in_a_deploy_workflow_is_routine_only_when_opted_in(self):
        file, heads = pin()
        self.assertEqual(self.tier(file, heads=heads), "YELLOW")
        self.assertEqual(self.tier(file, heads=heads, pol={}), "RED")
        owner_path = {**OPTED_IN, "_owner_approval_paths": [".github/workflows/"]}
        self.assertEqual(self.tier(file, heads=heads, pol=owner_path), "YELLOW")

    def test_pin_still_needs_the_owner_when_anything_is_off(self):
        file, heads = pin()
        self.assertEqual(self.tier(file, heads=heads, verified=False), "RED")
        self.assertEqual(self.tier(file, heads=heads, repo="acme/trading-app"), "RED")
        self.assertEqual(self.tier(file, heads=heads, pol={**OPTED_IN, "red_paths": [".github/workflows/"]}), "RED")
        self.assertEqual(self.tier(file, heads={}), "RED")
        other, other_heads = pin(action="someone/action")
        self.assertEqual(self.tier(other, heads=other_heads), "RED")
        extra = changed(file["filename"], f"    uses: actions/checkout@{NEW}", "    permissions: write-all",
                        removed=[f"    uses: actions/checkout@{OLD}"])
        self.assertEqual(self.tier(extra, heads=heads), "RED")
        self.assertEqual(self.tier(file, changed("src/app.py", "x = 1"), heads=heads), "RED")

    def test_login_code_is_automatic_only_below_listed_paths(self):
        login = changed("src/login/AuthService.java", "String secrets = read();")
        self.assertEqual(self.tier(login), "YELLOW")
        self.assertEqual(self.tier(login, pol={}), "RED")
        self.assertEqual(self.tier(login, repo="acme/trading-app"), "RED")
        self.assertEqual(self.tier(changed("frontend/auth.js", "x")), "RED")
        self.assertEqual(self.tier({**login, "previous_filename": "worker/AuthService.java", "status": "renamed"}), "RED")

    def test_credentials_and_configuration_are_not_source_code(self):
        for name in ("src/auth/server.pem", "src/.env", "src/auth/permissions.json", "src/iam/roles.tf", "src/Dockerfile"):
            with self.subTest(name=name):
                self.assertEqual(self.tier(changed(name, "x")), "RED")

    def test_other_red_rules_still_apply_to_listed_paths(self):
        self.assertEqual(self.tier(changed("src/auth/a.py", "max_loss = 5")), "RED")
        self.assertEqual(self.tier(changed("src/auth/a.py", "x = 1  # nosec")), "RED")
        self.assertEqual(self.tier(changed("src/auth/tests/test_a.py", "@pytest.mark.skip")), "RED")

    def test_deleting_stored_data_needs_the_owner(self):
        for line in ("DROP TABLE users;", "alter table a drop column b;", "TRUNCATE TABLE logs", "DELETE FROM users;",
                     "delete from users", "DELETE FROM app.users u"):
            with self.subTest(line=line):
                for pol in (OPTED_IN, {}):
                    self.assertEqual(self.tier(changed("src/db/change.sql", line), pol=pol), "RED")
        self.assertEqual(self.tier(changed("src/db/change.sql", "DELETE FROM users WHERE id = 1;")), "GREEN")
        self.assertEqual(self.tier(changed("src/db/change.sql", "DELETE FROM users u", "WHERE u.id = 1")), "GREEN")
        self.assertEqual(self.tier(changed("src/db/Dao.java", 'run("DELETE FROM users");')), "RED")
        self.assertEqual(self.tier(changed("src/db/Dao.java", 'run("DELETE FROM users WHERE id = ?");')), "GREEN")
        self.assertEqual(self.tier(changed("src/ui/Menu.java", 'label("Delete from list");')), "GREEN")
        self.assertEqual(self.tier(changed("tests/test_db.py", "DROP TABLE users")), "GREEN")

    def test_opting_in_is_a_loosening(self):
        for change in ({"auto_pins": True}, {"auto_code_paths": ["src"]}):
            self.assertEqual(analyze_policy_json_change({}, change)[0], "loosen")
            self.assertEqual(analyze_policy_json_change(change, {})[0], "tighten")

    def test_reaudit_reads_the_same_settings(self):
        path = ".github/governance/autoland.json"
        files = {("acme/.github", path): '{"auto_pins": true, "auto_code_paths": ["src"], "lease_hours": 1}',
                 ("acme/app", path): '{"auto_code_paths": []}', ("acme/bad", path): "not json"}

        def read(source, name, ref):
            self.assertEqual(ref, "HEAD")
            return files.get((source, name))

        self.assertEqual(opt_ins(read, "acme/app"), {"auto_pins": True, "auto_code_paths": []})
        self.assertEqual(opt_ins(read, "acme/bad"), {"auto_pins": True, "auto_code_paths": ["src"]})
        self.assertEqual(opt_ins(read, "other/app"), {})
        files[("acme/bad", path)] = '{"funds_path_repo": true}'
        login = changed("src/login/AuthService.java", "x")
        self.assertEqual(self.tier(login, pol=opt_ins(read, "acme/bad")), "RED")


if __name__ == "__main__":
    unittest.main()
