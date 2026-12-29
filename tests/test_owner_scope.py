"""Rules that judge a change by its effect, and deleted data, which always needs the Owner."""
from __future__ import annotations

import json
import unittest
import unittest.mock

from gates.notification_tier import analyze_policy_json_change, classify_pr_tier
from gates.owner_scope import opt_ins, settings_reader

OLD, NEW = "1" * 40, "2" * 40
LISTED = {"auto_code_paths": ["src", "app/src"]}
FUNDS = "acme/trading-app"


def changed(name, *added, removed=(), status="modified", at=1):
    patch = "\n".join([f"@@ -{at},1 +{at},1 @@", *("-" + line for line in removed), *("+" + line for line in added)])
    return {"filename": name, "status": status, "additions": len(added), "deletions": len(removed), "patch": patch}


def pin(name=".github/workflows/deploy-site.yml", action="CodeGovernanceLab/CloudDeployKit/.github/workflows/x.yml"):
    line = f"    uses: {action}@"
    head = f"on: push\njobs:\n  deploy:\n{line}{NEW}\n    secrets: inherit\n    environment: production\n"
    return changed(name, line + NEW, removed=[line + OLD], at=4), {name: head}


class OwnerScopeTests(unittest.TestCase):
    def tier(self, *files, pol=LISTED, repo="acme/app", heads=None, bases=None, verified=True):
        return classify_pr_tier(
            repo=repo, pr={"changed_files": len(files)}, pr_files=list(files), pol=dict(pol),
            head_contents=heads or {},
            base_contents=bases or {k: v.replace(NEW, OLD) for k, v in (heads or {}).items()},
            verify_sha_targets_fn=lambda _pairs: (verified, "checked"),
        )["tier"]

    def test_trusted_pin_is_routine_in_every_repository(self):
        file, heads = pin()
        blanket = {"_owner_approval_paths": [".github/workflows/"]}
        for repo, pol in (("acme/app", {}), ("acme/app", blanket), (FUNDS, blanket)):
            with self.subTest(repo=repo, pol=pol):
                self.assertEqual(self.tier(file, heads=heads, repo=repo, pol=pol), "YELLOW")

    def test_pin_still_needs_the_owner_when_anything_is_off(self):
        file, heads = pin()
        self.assertEqual(self.tier(file, heads=heads, verified=False), "RED")
        self.assertEqual(self.tier(file, heads=heads, pol={"auto_pins": False}), "RED")
        for key in ("red_paths", "owner_paths"):
            self.assertEqual(self.tier(file, heads=heads, pol={key: [".github/workflows/"]}), "RED")
        self.assertEqual(self.tier(file, heads=heads, pol={"_owner_approval_paths": [file["filename"]]}), "RED")
        self.assertEqual(self.tier(file, heads={}), "RED")
        own, own_heads = pin(action="acme/shared/.github/workflows/scan.yml")
        self.assertEqual(self.tier(own, heads=own_heads), "YELLOW")
        self.assertEqual(self.tier(own, heads=own_heads, repo="other/app"), "RED")
        other, other_heads = pin(action="someone/action")
        self.assertEqual(self.tier(other, heads=other_heads), "RED")
        name, text = next(iter(heads.items()))
        for more in ("    permissions: write-all\n", "    if: always()\n", "    timeout-minutes: 5\n"):
            self.assertEqual(self.tier(file, bases={name: text.replace(NEW, OLD)},
                                       heads={name: text + more}), "RED")
        self.assertEqual(self.tier(file, changed("src/app.py", "x = 1"), heads=heads), "RED")

    def test_settings_that_change_nothing_move_with_a_pin(self):
        name = ".github/workflows/deploy-site.yml"
        base = (f"on:\n  schedule:\n    - cron: '5 1 * * *'\njobs:\n  deploy:\n    uses: actions/checkout@{OLD}\n    timeout-minutes: 5\n"
                f"    with:\n      kit_ref: {OLD}\n      token: ${{{{ secrets.DEPLOY }}}}\n    environment: production\n")

        def judge(*edits, repo="acme/app", ok=True):
            head = base
            for old, new in edits:
                self.assertIn(old, head)
                head = head.replace(old, new)
            return classify_pr_tier(
                repo=repo, pr={"changed_files": 1}, pol={}, base_contents={name: base}, head_contents={name: head},
                pr_files=[changed(name, *[b for _, b in edits], removed=[a for a, _ in edits])],
                verify_sha_targets_fn=lambda _pairs: (ok, ""))["tier"]

        moved, ref = (f"checkout@{OLD}", f"checkout@{NEW}"), (f"kit_ref: {OLD}", f"kit_ref: {NEW}")
        cron, limit = ("5 1 * * *", "9 2 * * *"), ("timeout-minutes: 5", "timeout-minutes: 9")
        self.assertEqual(judge(moved, ref, limit, cron), "YELLOW")
        self.assertEqual(judge(limit), "YELLOW")
        self.assertEqual(judge(moved, ref, ok=False), "RED")
        self.assertEqual(judge(ref), "RED")
        self.assertEqual(judge(moved, (f"kit_ref: {OLD}", f"kit_ref: {'3' * 40}")), "RED")
        self.assertEqual(judge(limit, ("secrets.DEPLOY", "secrets.ADMIN")), "RED")
        self.assertEqual(judge(limit, repo=FUNDS), "YELLOW")
        self.assertEqual(judge(cron, repo=FUNDS), "RED")

    def test_login_code_is_automatic_only_below_listed_paths(self):
        login = changed("src/login/AuthService.java", "String token = issueSession();")
        self.assertEqual(self.tier(login), "YELLOW")
        self.assertEqual(self.tier(login, pol={}), "RED")
        self.assertEqual(self.tier(login, repo=FUNDS), "RED")
        self.assertEqual(self.tier(changed("frontend/auth.js", "if (user.role) next();")), "RED")
        self.assertEqual(self.tier({**login, "previous_filename": "worker/AuthService.java", "status": "renamed"}), "RED")

    def test_auto_code_paths_never_downgrade_iam_diffs_or_deploy_scripts(self):
        pol = {**LISTED, "auto_code_paths": ["src", "scripts"]}
        for line in (
            "val = secrets.API_KEY",
            "pool = 'projects/1/locations/global/workloadIdentityPools/gh'",
            "sa = 'bot@proj.iam.gserviceaccount.com'",
            "id-token: write",
            "resource = aws_iam_role",
        ):
            with self.subTest(line=line):
                self.assertEqual(self.tier(changed("src/login/AuthService.java", line), pol=pol), "RED")
                self.assertEqual(self.tier(changed("src/app.py", line), pol=pol), "RED")
        self.assertEqual(self.tier(changed("scripts/deploy/rollout.py", "run()"), pol=pol), "RED")
        self.assertEqual(self.tier(changed("src/infra/setup.py", "run()"), pol=pol), "RED")

    def test_credentials_and_configuration_are_not_source_code(self):
        for name in ("src/auth/server.pem", "src/.env", "src/auth/permissions.json", "src/iam/roles.tf", "src/Dockerfile"):
            with self.subTest(name=name):
                self.assertEqual(self.tier(changed(name, "x")), "RED")

    def test_other_red_rules_still_apply_to_listed_paths(self):
        for pol, repo in (({}, "acme/app"), (LISTED, FUNDS)):
            self.assertEqual(self.tier(changed("src/auth/a.py", "max_loss = 5"), pol=pol, repo=repo), "RED")
        self.assertEqual(self.tier(changed("src/auth/a.py", "x = 1  # nosec")), "RED")
        self.assertEqual(self.tier(changed("src/auth/tests/test_a.py", "@pytest.mark.skip")), "RED")

    def test_deleting_stored_data_needs_the_owner(self):
        for line in ("DROP TABLE users;", "alter table a drop column b;", "TRUNCATE TABLE logs", "DELETE FROM users;",
                     "delete from users", "DELETE FROM app.users u"):
            with self.subTest(line=line):
                for pol in (LISTED, {}):
                    self.assertEqual(self.tier(changed("src/db/change.sql", line), pol=pol), "RED")
        self.assertEqual(self.tier(changed("src/db/change.sql", "DELETE FROM users WHERE id = 1;")), "GREEN")
        self.assertEqual(self.tier(changed("src/db/change.sql", "DELETE FROM users u", "WHERE u.id = 1")), "GREEN")
        self.assertEqual(self.tier(changed("src/db/Dao.java", 'run("DELETE FROM users");')), "RED")
        self.assertEqual(self.tier(changed("src/db/Dao.java", 'run("DELETE FROM users WHERE id = ?");')), "GREEN")
        self.assertEqual(self.tier(changed("src/ui/Menu.java", 'label("Delete from list");')), "GREEN")
        self.assertEqual(self.tier(changed("tests/test_db.py", "DROP TABLE users")), "GREEN")
        renamed_from_test = {
            **changed("src/db/migrate.sql", "DROP TABLE users;"),
            "previous_filename": "tests/test_db.sql",
            "status": "renamed",
        }
        self.assertEqual(self.tier(renamed_from_test), "RED")
        renamed_within_tests = {
            **changed("tests/test_db_v2.py", "DROP TABLE users"),
            "previous_filename": "tests/test_db.py",
            "status": "renamed",
        }
        self.assertEqual(self.tier(renamed_within_tests), "GREEN")

    def workflow(self, old, new, name=".github/workflows/collect.yml", base=None, **kw):
        base = base if base is not None else (
            "on:\n  push:\n    branches: [main]\npermissions:\n  contents: read\njobs:\n  a:\n    if: github.ref == 'refs/heads/main'\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: python3 collect.py\n"
        )
        self.assertIn(old, base)
        head = base.replace(old, new)
        kw = {"pol": {}, "repo": "acme/app", **kw}
        return classify_pr_tier(
            repo=kw["repo"], pr={"changed_files": 1}, pol=kw["pol"], base_contents={name: base}, head_contents={name: head},
            pr_files=[changed(name, *new.splitlines(), removed=old.splitlines())])["tier"]

    def test_workflow_edit_without_new_access_is_routine_in_every_repository(self):
        edit = "python3 collect.py", "python3 collect.py --all"
        name = ".github/workflows/collect.yml"
        blanket = {"_owner_approval_paths": [".github/workflows/"]}
        for repo, pol in (("acme/app", {}), ("acme/app", blanket), (FUNDS, blanket)):
            with self.subTest(repo=repo, pol=pol):
                self.assertEqual(self.workflow(*edit, repo=repo, pol=pol), "YELLOW")
        self.assertEqual(self.workflow(*edit, name=".github/workflows/deploy.yml"), "RED")
        for pol in ({"auto_workflows": False}, {"red_paths": [".github/workflows/"]}, {"owner_paths": [".github/workflows/"]},
                    {"_owner_approval_paths": [name]}):
            with self.subTest(pol=pol):
                self.assertEqual(self.workflow(*edit, pol=pol), "RED")

    def test_workflow_that_checks_less_needs_the_owner(self):
        base = ("on:\n  pull_request:\n    paths-ignore: [docs/**]\npermissions:\n  contents: read\njobs:\n  a:\n"
                "    runs-on: ubuntu-latest\n    steps:\n      - uses: actions/checkout@" + OLD + "\n"
                "      - run: npm ci\n      - run: python3 -m pytest -q\n      - run: bash scripts/check_docs.sh\n")
        for old, new, want in (
            ("npm ci", "npm ci --no-audit", "YELLOW"), ("pytest -q", "pytest -q -x", "YELLOW"),
            ("    paths-ignore: [docs/**]\n", "", "YELLOW"),
            ("      - run: python3 -m pytest -q\n", "", "RED"), ("python3 -m pytest -q", "echo ok", "RED"),
            ("bash scripts/check_docs.sh", "true", "RED"), ("pytest -q", "pytest -q || true", "RED"),
            ("python3 -m pytest -q\n", "|\n          set +e\n          python3 -m pytest -q\n", "RED"),
            ("[docs/**]", "[docs/**, src/**]", "RED"), ("    paths-ignore: [docs/**]\n", "    paths: [src/**]\n", "RED"),
            ("      - run: npm ci\n", "      - run: npm ci\n        if: false\n", "RED"),
            ("  pull_request:\n    paths-ignore: [docs/**]\n", "  push:\n", "RED"),
            ("      - uses: actions/checkout@" + OLD + "\n", "", "RED"),
            ("npm ci", "python3 trade.py --max_loss 5", "RED"),
        ):
            with self.subTest(old=old, new=new):
                self.assertEqual(self.workflow(old, new, base=base), want)

    def overrides(self, base, head, repo="ops/records", at="autoland/policy-overrides.json"):
        name = "autoland/policy-overrides.json"
        return classify_pr_tier(
            repo=repo, pr={"changed_files": 1}, pol={"owner_paths": [name]}, pr_files=[changed(name, "x", removed=["y"])],
            base_contents={name: json.dumps(base)}, head_contents={name: json.dumps(head)}, overrides_path=at)["tier"]

    def test_only_registering_timers_is_routine(self):
        timer = {"check.yml": {"every_minutes": 30}}
        base = {"acme/app": {"merge_deploys": True, "run_watch": {"a.yml": {"max_open_hours": 6}}}}
        app = base["acme/app"]
        self.assertEqual(self.overrides(base, {**base, "acme/other": {"timers": timer}}), "YELLOW")
        self.assertEqual(self.overrides(base, {"acme/app": {**app, "timers": timer}}), "YELLOW")
        self.assertEqual(self.overrides({"acme/app": {**app, "timers": timer}}, base), "YELLOW")
        for head in (
            {}, {"acme/app": {"merge_deploys": True}}, {"acme/app": {**app, "merge_deploys": False}},
            {"acme/app": {**app, "timers": timer, "auto_code_paths": ["src"]}}, {**base, FUNDS: {"timers": timer}},
            {"acme/app": {**app, "timers": {"deploy-site.yml": {"every_minutes": 30}}}}, {"acme/app": []}, {"acme/app": {**app, "timers": []}},
        ):
            with self.subTest(head=head):
                self.assertEqual(self.overrides(base, head), "RED")
        self.assertEqual(self.overrides({FUNDS: {"timers": timer}}, {FUNDS: {}}), "RED")
        self.assertEqual(self.overrides(base, {**base, "acme/other": {"timers": timer}}, at=""), "RED")

    def test_only_what_is_deployed_goes_live(self):
        pol = {"merge_deploys": True, "deploy_paths": ["worker"]}
        test, live = changed("tests/test_a.py", "x = 1", removed=["x = 2"]), changed("worker/a.py", "x = 1")
        self.assertEqual(self.tier(test, pol=pol), "GREEN")
        self.assertEqual(self.tier(test, pol={"merge_deploys": True}), "RED")
        self.assertEqual(self.tier(test, live, pol=pol), "RED")
        self.assertEqual(self.tier({**test, "status": "renamed", "previous_filename": "worker/b.py"}, pol=pol), "RED")
        self.assertEqual(self.tier(changed("deploy/run.py", "x"), pol=pol), "RED")
        self.assertNotIn(analyze_policy_json_change({"merge_deploys": True}, pol)[0], ("noop", "tighten"))

    def test_privileged_workflows_never_qualify_for_auto_workflows(self):
        edit = "python3 collect.py", "python3 collect.py --all"
        privileged_bases = (
            "on:\n  push:\npermissions:\n  contents: read\njobs:\n  a:\n    runs-on: ubuntu-latest\n    env:\n      KEY: ${{ secrets.KEY }}\n    steps:\n      - run: python3 collect.py\n",
            "on:\n  push:\npermissions:\n  contents: write\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: python3 collect.py\n",
            "on:\n  push:\npermissions:\n  contents: read\n  id-token: write\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: python3 collect.py\n",
            "on:\n  push:\npermissions:\n  contents: read\njobs:\n  a:\n    runs-on: ubuntu-latest\n    environment: prod\n    steps:\n      - run: python3 collect.py\n",
            "on:\n  push:\njobs:\n  a:\n    runs-on: ubuntu-latest\n    steps:\n      - run: python3 collect.py\n",
        )
        for base in privileged_bases:
            with self.subTest(base=base.splitlines()[2]):
                self.assertEqual(self.workflow(*edit, base=base), "RED")

    def test_workflow_that_gains_access_or_loses_a_condition_needs_the_owner(self):
        step, job = "      - run: python3 collect.py\n", "    runs-on: ubuntu-latest\n"
        for old, new in (
            (step, step + "        env:\n          OTHER: ${{ secrets.OTHER }}\n"),
            (step, step + "        env:\n          AGAIN: ${{ secrets.KEY }}\n"),
            (step, step + "        env:\n          T: ${{ github.token }}\n"),
            (step, step + "      - uses: actions/checkout@" + NEW + "\n"),
            (step, step + "        continue-on-error: true\n"),
            (job, "    runs-on: self-hosted\n"), (job, "    runs-on: home\n"), (job, job + "    environment: private\n"),
            ("contents: read", "contents: write"), ("  contents: read\n", "  contents: read\n  id-token: write\n"),
            ("permissions:\n  contents: read\n", ""), ("    if: github.ref == 'refs/heads/main'\n", ""),
            ("    branches: [main]\n", ""), ("  push:\n", "  pull_request_target:\n  push:\n"),
            ("  push:\n", "  issue_comment:\n  push:\n"), ("  push:\n", "  pull_request:\n  push:\n"),
            ("  push:\n", "  schedule:\n    - cron: '5 1 * * *'\n  push:\n"),
            ("  push:\n", "  workflow_dispatch:\n  push:\n"),
            ("  push:\n", "  release:\n  push:\n"),
            ("  push:\n", "  merge_group:\n  push:\n"),
        ):
            with self.subTest(new=new):
                self.assertEqual(self.workflow(old, new), "RED")
        schedule_base = (
            "on:\n  schedule:\n    - cron: '5 1 * * *'\npermissions:\n  contents: read\njobs:\n  a:\n"
            "    runs-on: ubuntu-latest\n    steps:\n      - run: python3 collect.py\n"
        )
        self.assertEqual(self.workflow("  schedule:\n", "  push:\n  schedule:\n", base=schedule_base), "RED")

    def test_a_condition_that_spans_lines_is_compared_whole(self):
        name = ".github/workflows/collect.yml"
        base = ("on:\n  push:\n    branches:\n      - main\n    tags:\n    - v1\npermissions:\n  contents: read\njobs:\n  a:\n    if: >-\n      github.actor == 'me' &&\n      github.ref == 'refs/heads/main'\n"
                "    steps:\n      - if: always()\n        run: |\n          echo one\n")
        for old, new, want in (("      - main\n", "      - main\n      - dev\n", "RED"), (" &&\n      github.ref == 'refs/heads/main'", "", "RED"),
                               ("== 'me'", "!= 'me'", "RED"), ("echo one", "echo two", "YELLOW")):
            with self.subTest(new=new):
                self.assertIn(old, base)
                tier = classify_pr_tier(
                    repo="acme/app", pr={"changed_files": 1}, pol={},
                    base_contents={name: base}, head_contents={name: base.replace(old, new)},
                    pr_files=[changed(name, *new.splitlines(), removed=old.splitlines())])["tier"]
                self.assertEqual(tier, want)

    def test_a_name_is_not_a_credential(self):
        for name in ("img/secret/wall.png", "docs/token-guide.md", "tests/test_auth_flow.py"):
            with self.subTest(name=name):
                for pol in ({}, {"funds_path_repo": True}):
                    self.assertNotEqual(self.tier(changed(name, "secrets = 1"), pol=pol), "RED")
        self.assertEqual(self.tier(changed("tests/test_live_approval.py", "x")), "GREEN")
        for name in ("tests/approvals/live.json", "docs/approvals/2026.md"):
            self.assertEqual(self.tier(changed(name, "x")), "RED")
        for name in ("tests/auth/server.pem", "tests/.env", "tests/credentials.json"):
            with self.subTest(name=name):
                self.assertEqual(self.tier(changed(name, "x"), pol={}), "RED")

    def test_login_code_needs_the_owner_when_it_changes_who_gets_in(self):
        for line in ("if user.age > 3:", "return True", "check(user)", "session.ttl = 9", "allow = 1", "a || b"):
            with self.subTest(line=line):
                self.assertEqual(self.tier(changed("src/auth/login.py", line), pol={}), "RED")
                self.assertEqual(self.tier(changed("src/auth/login.py", removed=[line]), pol={}), "RED")
        self.assertEqual(self.tier(changed("src/auth/login.py", 'title = "Hello"'), pol={}), "GREEN")
        self.assertEqual(self.tier(changed("src/auth/login.css", "color: red;"), pol={}), "GREEN")
        self.assertEqual(self.tier(changed("src/game/SecretPage.java", "return 1;"), pol={}), "GREEN")
        moved = {**changed("src/old.py", "x = 1", status="renamed"), "previous_filename": "src/auth/guard.py"}
        self.assertEqual(self.tier(moved, pol={}), "RED")

    def test_a_first_list_of_owner_paths_is_not_a_tightening(self):
        rule = {"owner_approval_paths": ["a"]}
        for base, head in (({}, rule), (rule, {})):
            self.assertNotIn(analyze_policy_json_change(base, head)[0], ("tighten", "noop"))
        self.assertEqual(analyze_policy_json_change(rule, {"owner_approval_paths": ["a", "b"]})[0], "tighten")

    def test_a_repository_can_only_become_stricter_without_the_owner(self):
        for loose, strict in (({}, {"auto_pins": False}), ({}, {"auto_workflows": False}), ({"auto_code_paths": ["src"]}, {})):
            self.assertEqual(analyze_policy_json_change(strict, loose)[0], "loosen")
            self.assertEqual(analyze_policy_json_change(loose, strict)[0], "tighten")
        self.assertEqual(analyze_policy_json_change({"auto_pins": True}, {})[0], "noop")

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
        login = changed("src/login/AuthService.java", "return token;")
        self.assertEqual(self.tier(login, pol=opt_ins(read, "acme/bad")), "RED")

    def test_settings_reader_keeps_one_token_per_account(self):
        asked = []
        read = settings_reader(lambda *a: a, lambda owner: asked.append(owner) or f"t-{owner}", {"acme": "t"})
        self.assertEqual(read("acme/app", "p", "HEAD"), ("t", "acme/app", "p", "HEAD"))
        self.assertEqual([read("ops/a", "p", "HEAD")[0], read("ops/b", "p", "HEAD")[0]], ["t-ops", "t-ops"])
        self.assertEqual(asked, ["ops"])

    def test_reaudit_reads_protected_paths_and_private_overrides(self):
        files = {
            ("acme/.github", ".github/governance/autoland.json"): '{"auto_workflows": true, "owner_paths": ["a"]}',
            ("acme/app", ".github/governance/policy.json"): '{"owner_approval_paths": [".github/workflows/"]}',
            ("acme/inner", "governance/policy.json"): '{"autoland": {"auto_workflows": false}}',
            ("ops/records", "autoland/policy-overrides.json"):
                '{"Acme/App": {"owner_paths": ["b"]}, "acme/inner": {"auto_code_paths": ["src"]}}',
        }

        def read(source, name, _ref):
            return files.get((source, name))

        self.assertEqual(opt_ins(read, "acme/inner"), {"auto_workflows": False, "owner_paths": ["a"]})
        with unittest.mock.patch.dict("os.environ", {"AGENTOPS_POLICY_OVERRIDES_REPO": "ops/records"}):
            app = opt_ins(read, "acme/app")
            self.assertEqual(opt_ins(read, "acme/inner")["auto_code_paths"], ["src"])
        self.assertEqual(app, {"auto_workflows": True, "owner_paths": ["a", "b"], "_owner_approval_paths": [".github/workflows/"]})
        self.assertEqual(self.workflow("collect.py", "other.py", pol=app), "YELLOW")
        self.assertEqual(self.workflow("collect.py", "other.py", pol=opt_ins(read, "acme/inner")), "RED")


if __name__ == "__main__":
    unittest.main()
