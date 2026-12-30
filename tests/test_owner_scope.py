"""Rules that judge a change by its effect, and deleted data, which always needs the Owner."""
from __future__ import annotations

import json
import unittest
import unittest.mock

from gates.notification_tier import analyze_policy_json_change, classify_pr_tier
from gates.owner_scope import opt_ins, settings_reader

OLD, NEW = "1" * 40, "2" * 40
EMPTY_BLOB = "e69de29bb2d1d6434b8b29ae775ad8c2e48c5391"
FUNDS = "acme/trading-app"


def changed(name, *added, removed=(), status="modified", at=1):
    patch = "\n".join([f"@@ -{at},1 +{at},1 @@", *("-" + line for line in removed), *("+" + line for line in added)])
    return {"filename": name, "status": status, "additions": len(added), "deletions": len(removed), "patch": patch}


def pin(name=".github/workflows/deploy-site.yml", action="CodeGovernanceLab/CloudDeployKit/.github/workflows/x.yml"):
    line = f"    uses: {action}@"
    head = f"on: push\njobs:\n  deploy:\n{line}{NEW}\n    secrets: inherit\n    environment: production\n"
    return changed(name, line + NEW, removed=[line + OLD], at=4), {name: head}


class OwnerScopeTests(unittest.TestCase):
    def tier(self, *files, pol=(), repo="acme/app", heads=None, bases=None, verified=True):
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
        for action in ("acme/shared/.github/workflows/scan.yml", "someone/action"):
            other, other_heads = pin(action=action)
            self.assertEqual(self.tier(other, heads=other_heads, repo="other/app"), "YELLOW")
            self.assertEqual(self.tier(other, heads=other_heads, repo="other/app", verified=False), "RED")
        name, text = next(iter(heads.items()))
        for more, want in (("    permissions: write-all\n", "RED"), ("    if: always()\n", "YELLOW"),
                           ("    timeout-minutes: 5\n", "YELLOW")):
            self.assertEqual(self.tier(file, bases={name: text.replace(NEW, OLD)}, heads={name: text + more}), want)
        self.assertEqual(self.tier(file, changed("src/app.py", "x = 1"), heads=heads), "YELLOW")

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
        self.assertEqual(judge(ref), "YELLOW")
        self.assertEqual(judge(ref, repo=FUNDS), "RED")
        self.assertEqual(judge(limit, ("secrets.DEPLOY", "secrets.ADMIN")), "RED")
        self.assertEqual(judge(limit, repo=FUNDS), "YELLOW")
        self.assertEqual(judge(cron, repo=FUNDS), "RED")

    def test_ordinary_code_needs_nobody_outside_the_funds_path(self):
        for name, line in (
            ("src/login/AuthService.java", "if (token == null) return issueSession();"), ("src/app.py", "max_loss = 5"),
            ("frontend/auth.js", "if (user.role) next();"), ("src/app.py", "val = secrets.API_KEY"), ("Dockerfile", "RUN x"),
            ("scripts/deploy/rollout.py", "run()"), ("scripts/apply_secrets.sh", "run"), ("wrangler.toml", "a = 1"),
            ("approvals/view.py", "x = 1"),
        ):
            with self.subTest(name=name):
                self.assertEqual(self.tier(changed(name, line)), "GREEN")
                self.assertEqual(self.tier(changed(name, line), repo=FUNDS), "RED")

    def test_a_scan_rule_that_names_an_identity_pool_grants_nothing(self):
        line = "regex = 'projects/1/locations/global/workloadIdentityPools'"
        self.assertEqual(self.tier(changed(".githooks/.gitleaks.toml", line)), "GREEN")
        self.assertEqual(self.tier(changed(".githooks/rules.toml", line)), "RED")
        # The active rules of a repository stay with the Owner when they get weaker.
        self.assertEqual(self.tier(changed(".gitleaks.toml", "[allowlist]")), "RED")

    def test_new_cloud_access_and_key_files_need_the_owner_everywhere(self):
        for line in ("pool = 'projects/1/locations/global/workloadIdentityPools/gh'",
                     "sa = 'bot@proj.iam.gserviceaccount.com'", "id-token: write", "resource = aws_iam_role"):
            with self.subTest(line=line):
                self.assertEqual(self.tier(changed("src/app.py", line)), "RED")
                self.assertEqual(self.tier(changed("src/app.py", removed=[line])), "GREEN")
                self.assertEqual(self.tier(changed("tests/test_app.py", line)), "GREEN")
        for name in ("src/auth/server.pem", "src/.env", "src/auth/permissions.json", "src/iam/roles.tf"):
            with self.subTest(name=name):
                self.assertEqual(self.tier(changed(name, "x")), "RED")
                self.assertEqual(self.tier(changed(name, removed=["x"], status="removed")), "GREEN")
        self.assertEqual(self.tier(changed("src/.env.example", "x")), "GREEN")

    def test_weaker_checks_need_the_owner_everywhere(self):
        self.assertEqual(self.tier(changed("src/auth/a.py", "x = 1  # nosec")), "RED")
        self.assertEqual(self.tier(changed("src/auth/tests/test_a.py", "@pytest.mark.skip")), "RED")

    def test_an_empty_new_file_is_a_complete_diff(self):
        empty = {"filename": "src/pkg/__init__.py", "status": "added", "additions": 0, "deletions": 0}
        self.assertEqual(self.tier({**empty, "sha": EMPTY_BLOB}), "GREEN")
        self.assertEqual(self.tier({**empty, "sha": OLD}), "RED")

    def test_money_words_in_tests_and_records_move_no_money(self):
        for name in ("tests/fixtures/cap.json", "tests/test_cap.py", "docs/research/run.json"):
            with self.subTest(name=name):
                self.assertEqual(self.tier(changed(name, '"max_loss": 5'), repo=FUNDS), "GREEN")

    def test_deleting_stored_data_needs_the_owner(self):
        for line in ("DROP TABLE users;", "alter table a drop column b;", "TRUNCATE TABLE logs", "TRUNCATE logs;",
                     "truncate app.logs cascade", "DELETE FROM users;",
                     "delete from users", "DELETE FROM app.users u"):
            with self.subTest(line=line):
                for pol in ({},):
                    self.assertEqual(self.tier(changed("src/db/change.sql", line), pol=pol), "RED")
        self.assertEqual(self.tier(changed("src/db/change.sql", "DELETE FROM users WHERE id = 1;")), "GREEN")
        self.assertEqual(self.tier(changed("src/db/change.sql", "DELETE FROM users u", "WHERE u.id = 1")), "GREEN")
        self.assertEqual(self.tier(changed("src/db/Dao.java", 'run("DELETE FROM users");')), "RED")
        self.assertEqual(self.tier(changed("src/db/Dao.java", 'run("DELETE FROM users WHERE id = ?");')), "GREEN")
        self.assertEqual(self.tier(changed("src/db/change.sql", "-- we truncate long names;")), "GREEN")
        self.assertEqual(self.tier(changed("src/ui/text.py", "truncate names;")), "GREEN")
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
        for path, funds in (("deploy.yml", "RED"), ("pilot-stop.yml", "RED"), ("rebalance.yml", "RED"),
                            ("execution-report-heartbeat.yml", "YELLOW")):
            with self.subTest(path=path):
                self.assertEqual(self.workflow(*edit, name=".github/workflows/" + path), "YELLOW")
                self.assertEqual(self.workflow(*edit, name=".github/workflows/" + path, repo=FUNDS), funds)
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
            ("      - uses: actions/checkout@" + OLD + "\n", "", "YELLOW"),
            ("      - run: npm ci\n", "      - run: npm ci\n        continue-on-error: true\n", "RED"),
        ):
            with self.subTest(old=old, new=new):
                self.assertEqual(self.workflow(old, new, base=base), want)
        inline = "on: [push, pull_request]\npermissions: read-all\njobs:\n  a:\n    steps:\n      - run: pytest\n"
        self.assertEqual(self.workflow("[push, pull_request]", "[push]", base=inline), "RED")

    def test_the_word_secrets_in_a_title_uses_none(self):
        run = "      - run: python3 collect.py\n"
        for step, want in (("      - name: Scan for secrets\n", "YELLOW"),
                           ("      - name: Scan ${{ toJSON(secrets) }}\n", "RED"),
                           ("      - env: {ALL: \"${{ toJSON(secrets) }}\"}\n", "RED")):
            with self.subTest(step=step):
                self.assertEqual(self.workflow(run, step + "        run: python3 collect.py\n"), want)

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
            {"acme/app": {**app, "timers": timer, "red_paths": ["src"]}}, {**base, FUNDS: {"timers": {"rebalance.yml": {"every_minutes": 30}}}},
            {"acme/app": {**app, "timers": {"deploy-site.yml": {"every_minutes": 30}}}}, {"acme/app": []}, {"acme/app": {**app, "timers": []}},
        ):
            with self.subTest(head=head):
                self.assertEqual(self.overrides(base, head), "RED")
        self.assertEqual(self.overrides({FUNDS: {"timers": timer}}, {FUNDS: {}}), "YELLOW")
        self.assertEqual(self.overrides({FUNDS: {"timers": {"pilot-run.yml": {"every_minutes": 30}}}}, {FUNDS: {}}), "RED")
        self.assertEqual(self.overrides(base, {**base, "acme/other": {"timers": timer}}, at=""), "RED")

    def test_only_what_is_deployed_goes_live(self):
        pol = {"merge_deploys": True, "deploy_paths": ["worker"]}
        test, live = changed("tests/test_a.py", "x = 1", removed=["x = 2"]), changed("worker/a.py", "x = 1")
        self.assertEqual(self.tier(test, pol=pol), "GREEN")
        self.assertEqual(self.tier(test, pol={"merge_deploys": True}), "RED")
        self.assertEqual(self.tier(test, live, pol=pol), "RED")
        self.assertEqual(self.tier({**test, "status": "renamed", "previous_filename": "worker/b.py"}, pol=pol), "RED")
        self.assertEqual(self.tier(changed("deploy/run.py", "x"), pol=pol), "RED")
        self.assertEqual(self.tier(live, pol={**pol, "auto_rollback": True}), "GREEN")
        self.assertEqual(analyze_policy_json_change({}, {"auto_rollback": True})[0], "loosen")
        self.assertNotIn(analyze_policy_json_change({"merge_deploys": True}, pol)[0], ("noop", "tighten"))

    def test_a_workflow_that_holds_access_may_change_what_it_runs(self):
        edit = "python3 collect.py", "python3 collect.py --all"
        for more in ("permissions:\n  contents: read\njobs:\n  a:\n    env:\n      KEY: ${{ secrets.KEY }}\n",
                     "permissions:\n  contents: write\njobs:\n  a:\n", "jobs:\n  a:\n",
                     "permissions:\n  contents: read\njobs:\n  a:\n    environment: prod\n"):
            base = f"on:\n  push:\n{more}    runs-on: ubuntu-latest\n    steps:\n      - run: python3 collect.py\n"
            with self.subTest(more=more):
                self.assertEqual(self.workflow(*edit, base=base), "YELLOW")

    HELD = ("on:\n  push:\n    branches:\n      - main\n    tags:\n    - v1\npermissions:\n  contents: read\njobs:\n  a:\n"
            "    if: >-\n      github.actor == 'me' &&\n      github.ref == 'refs/heads/main'\n    runs-on: ubuntu-latest\n"
            "    environment: site\n    env:\n      KEY: ${{ secrets.KEY }}\n    steps:\n      - run: python3 collect.py\n")

    def test_workflow_that_gains_access_needs_the_owner(self):
        step, job = "      - run: python3 collect.py\n", "    runs-on: ubuntu-latest\n"
        for old, new, want in (
            (step, step + "        env:\n          OTHER: ${{ secrets.OTHER }}\n", "RED"),
            (step, step + "        env:\n          OTHER: ${{ secrets['OTHER'] }}\n", "RED"),
            (step, step + "        env:\n          ALL: ${{ toJSON(secrets) }}\n", "RED"),
            (step, step + "        env:\n          AGAIN: ${{ secrets.KEY }}\n", "YELLOW"),
            (step, step + "        env:\n          T: ${{ secrets.GITHUB_TOKEN }}\n", "YELLOW"),
            (step, step + "      # uses secrets.OTHER\n", "YELLOW"),
            (step, step + "      - uses: actions/checkout@" + NEW + "\n", "YELLOW"),
            (step, step + "      - uses: actions/checkout@v4\n", "RED"),
            (step, step + "      - uses: someone/tool@" + NEW + "\n", "RED"),
            (step, step + "      - uses: actions/checkout@" + NEW + "\n        with:\n          repository: someone/tool\n", "RED"),
            (step, step + "        continue-on-error: true\n", "YELLOW"),
            (job, "    runs-on: self-hosted\n", "RED"), (job, "    runs-on: home\n", "RED"),
            (job, "    runs-on: ${{ vars.RUNNER }}\n", "RED"), (job, "    runs-on: ubuntu-24.04\n", "YELLOW"),
            ("environment: site", "environment: private", "RED"),
            ("    environment: site\n", "    environment:\n      name: site\n      url: https://a.example\n", "YELLOW"),
            ("contents: read", "contents: write", "RED"), ("  contents: read\n", "  contents: read\n  id-token: write\n", "RED"),
            ("  push:\n", "  pull_request_target:\n  push:\n", "RED"), ("  push:\n", "  issue_comment:\n  push:\n", "RED"),
            ("  push:\n", "  pull_request:\n  push:\n", "RED"),
            ("  push:\n", "  schedule:\n    - cron: '5 1 * * *'\n  push:\n", "YELLOW"),
            ("  push:\n", "  workflow_dispatch:\n  push:\n", "YELLOW"),
        ):
            with self.subTest(new=new):
                self.assertEqual(self.workflow(old, new, base=self.HELD), want)

    def test_only_a_trusted_workflow_may_change_its_own_runner(self):
        job, held = "    runs-on: old-name\n", self.HELD.replace("runs-on: ubuntu-latest", "runs-on: old-name")
        plain = held.replace("    environment: site\n    env:\n      KEY: ${{ secrets.KEY }}\n", "")
        two = "    runs-on: new-name\n    steps:\n      - run: python3 collect.py\n  b:\n    runs-on: third\n"
        for base, new, want in ((held, "    runs-on: new-name\n", "YELLOW"), (held, "    runs-on: [self-hosted, new-name]\n", "YELLOW"),
                                (held, "    runs-on: ubuntu-latest\n", "YELLOW"), (held, two, "RED"),
                                (plain, "    runs-on: new-name\n", "RED"), (self.HELD, "    runs-on: new-name\n", "RED"),
                                (held, "    runs-on: new-name\n    env:\n      B: ${{ secrets.B }}\n", "RED")):
            with self.subTest(new=new, base=base):
                self.assertEqual(self.workflow(job if job in base else "    runs-on: ubuntu-latest\n", new, base=base), want)

    def test_workflow_that_loses_a_guard_needs_the_owner(self):
        for old, new, want in (
            ("permissions:\n  contents: read\n", "", "RED"), ("    environment: site\n", "", "RED"),
            ("      - main\n", "      - main\n      - dev\n", "RED"),
            (" &&\n      github.ref == 'refs/heads/main'", "", "RED"), ("== 'me'", "!= 'me'", "RED"),
            ("python3 collect.py", "python3 other.py", "YELLOW"),
        ):
            with self.subTest(old=old, new=new):
                self.assertEqual(self.workflow(old, new, base=self.HELD), want)
        # Without access there is nothing to guard.
        open_base = self.HELD.replace("    environment: site\n    env:\n      KEY: ${{ secrets.KEY }}\n", "")
        self.assertEqual(self.workflow("== 'me'", "!= 'me'", base=open_base), "YELLOW")

    def test_a_deleted_workflow_matters_when_it_was_a_check(self):
        name = ".github/workflows/x.yml"
        for trigger, want, funds in (("push:", "GREEN", "GREEN"), ("schedule:", "GREEN", "RED"), ("pull_request:", "RED", "RED")):
            for repo, tier in (("acme/app", want), (FUNDS, funds)):
                with self.subTest(trigger=trigger, repo=repo):
                    found = self.tier(changed(name, removed=["x"], status="removed"), repo=repo,
                                      bases={name: f"on:\n  {trigger}\njobs:\n"}, heads={})
                    self.assertEqual(found, tier if tier == "RED" else "YELLOW")
        self.assertEqual(self.tier(changed(name, removed=["x"], status="removed")), "RED")

    def test_a_name_is_not_a_credential(self):
        for name in ("img/secret/wall.png", "docs/token-guide.md", "tests/test_auth_flow.py"):
            with self.subTest(name=name):
                for pol in ({}, {"funds_path_repo": True}):
                    self.assertNotEqual(self.tier(changed(name, "secrets = 1"), pol=pol), "RED")
        self.assertEqual(self.tier(changed("tests/test_live_approval.py", "x"), repo=FUNDS), "GREEN")
        for name in ("tests/approvals/live.json", "docs/approvals/2026.md"):
            self.assertEqual(self.tier(changed(name, "x"), repo=FUNDS), "RED")
        for name in ("tests/auth/server.pem", "tests/.env"):
            with self.subTest(name=name):
                self.assertEqual(self.tier(changed(name, "x"), pol={}), "RED")

    def test_login_code_needs_the_owner_when_it_changes_who_may_move_money(self):
        for line in ("if user.age > 3:", "return True", "check(user)", "session.ttl = 9", "allow = 1", "a || b"):
            with self.subTest(line=line):
                self.assertEqual(self.tier(changed("src/auth/login.py", line), repo=FUNDS), "RED")
                self.assertEqual(self.tier(changed("src/auth/login.py", removed=[line]), repo=FUNDS), "RED")
        self.assertEqual(self.tier(changed("src/auth/login.py", 'title = "Hello"'), repo=FUNDS), "GREEN")
        self.assertEqual(self.tier(changed("src/auth/login.css", "color: red;"), repo=FUNDS), "GREEN")
        self.assertEqual(self.tier(changed("src/game/SecretPage.java", "return 1;"), repo=FUNDS), "GREEN")
        moved = {**changed("src/old.py", "x = 1", status="renamed"), "previous_filename": "src/auth/guard.py"}
        self.assertEqual(self.tier(moved, repo=FUNDS), "RED")

    def test_a_first_list_of_owner_paths_is_not_a_tightening(self):
        rule = {"owner_approval_paths": ["a"]}
        for base, head in (({}, rule), (rule, {})):
            self.assertNotIn(analyze_policy_json_change(base, head)[0], ("tighten", "noop"))
        self.assertEqual(analyze_policy_json_change(rule, {"owner_approval_paths": ["a", "b"]})[0], "tighten")

    def test_a_repository_can_only_become_stricter_without_the_owner(self):
        for loose, strict in (({}, {"auto_pins": False}), ({}, {"auto_workflows": False}), ({"auto_rollback": True}, {})):
            self.assertEqual(analyze_policy_json_change(strict, loose)[0], "loosen")
            self.assertEqual(analyze_policy_json_change(loose, strict)[0], "tighten")
        self.assertEqual(analyze_policy_json_change({"auto_pins": True}, {})[0], "noop")

    def test_reaudit_reads_the_same_settings(self):
        path = ".github/governance/autoland.json"
        files = {("acme/.github", path): '{"auto_pins": true, "red_paths": ["src"], "lease_hours": 1}',
                 ("acme/app", path): '{"red_paths": []}', ("acme/bad", path): "not json"}

        def read(source, name, ref):
            self.assertEqual(ref, "HEAD")
            return files.get((source, name))

        self.assertEqual(opt_ins(read, "acme/app"), {"auto_pins": True, "red_paths": []})
        self.assertEqual(opt_ins(read, "acme/bad"), {"auto_pins": True, "red_paths": ["src"]})
        self.assertEqual(opt_ins(read, "other/app"), {})
        files[("acme/app", path)] = '{"funds_path_repo": true, "red_paths": []}'
        login = changed("src/login/AuthService.java", "return token;")
        self.assertEqual(self.tier(login, pol=opt_ins(read, "acme/app")), "RED")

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
                '{"Acme/App": {"owner_paths": ["b"]}, "acme/inner": {"red_paths": ["src"]}}',
        }

        def read(source, name, _ref):
            return files.get((source, name))

        self.assertEqual(opt_ins(read, "acme/inner"), {"auto_workflows": False, "owner_paths": ["a"]})
        with unittest.mock.patch.dict("os.environ", {"AGENTOPS_POLICY_OVERRIDES_REPO": "ops/records"}):
            app = opt_ins(read, "acme/app")
            self.assertEqual(opt_ins(read, "acme/inner")["red_paths"], ["src"])
        self.assertEqual(app, {"auto_workflows": True, "owner_paths": ["a", "b"], "_owner_approval_paths": [".github/workflows/"]})
        self.assertEqual(self.workflow("collect.py", "other.py", pol=app), "YELLOW")
        self.assertEqual(self.workflow("collect.py", "other.py", pol=opt_ins(read, "acme/inner")), "RED")


if __name__ == "__main__":
    unittest.main()
