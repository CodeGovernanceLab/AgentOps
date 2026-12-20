"""A changed `uses:` line is never a plain version bump, with or without a list dash."""
import unittest

from gates.notification_tier import TIER_RED, classify_pr_tier, is_workflow_version_bump_patch

WORKFLOW = ".github/workflows/ci.yml"


def workflow(step: str) -> str:
    return (
        "name: ci\non: [push]\npermissions:\n  contents: read\n"
        "jobs:\n  build:\n    runs-on: ubuntu-latest\n    steps:\n      " + step + "\n"
    )


def patch(old: str, new: str) -> str:
    return (
        "@@ -6,4 +6,4 @@ jobs:\n   build:\n     runs-on: ubuntu-latest\n     steps:\n"
        f"-      {old}\n+      {new}\n"
    )


def classify(old: str, new: str) -> dict:
    return classify_pr_tier(
        repo="Acme/app",
        pr={"number": 1, "user": {"login": "cgl-agent-builder[bot]"}, "labels": [],
            "head": {"ref": "feat/x", "sha": "a" * 40}, "base": {"ref": "main"}},
        pr_files=[{"filename": WORKFLOW, "status": "modified", "additions": 1,
                   "deletions": 1, "changes": 2, "patch": patch(old, new)}],
        pol={},
        base_contents={WORKFLOW: workflow(old)},
        head_contents={WORKFLOW: workflow(new)},
    )


class UsesLineVersionBump(unittest.TestCase):
    def test_tag_bump_of_untrusted_action_in_a_step_list_needs_the_owner(self):
        for old, new in (
            ("- uses: vendor/tool@1.0", "- uses: vendor/tool@2.0"),
            ("-   uses: vendor/tool@1.2.3", "-   uses: vendor/tool@1.2.4"),
            ("- uses: docker://vendor/image@1.0", "- uses: docker://vendor/image@1.1"),
        ):
            with self.subTest(old=old):
                self.assertFalse(is_workflow_version_bump_patch(patch(old, new))[0])
                self.assertEqual(classify(old, new)["tier"], TIER_RED)

    def test_other_guarded_keys_behind_a_list_dash_are_not_version_bumps(self):
        for old, new in (
            ("- if: matrix.py == 3.11", "- if: matrix.py == 3.12"),
            ("- environment: stage-1.0", "- environment: stage-2.0"),
        ):
            with self.subTest(old=old):
                self.assertFalse(is_workflow_version_bump_patch(patch(old, new))[0])

    def test_ordinary_version_bumps_still_qualify(self):
        for old, new in (
            ("- run: pip install tool==1.0", "- run: pip install tool==2.0"),
            ("  python-version: 3.11", "  python-version: 3.12"),
        ):
            with self.subTest(old=old):
                self.assertTrue(is_workflow_version_bump_patch(patch(old, new))[0])


if __name__ == "__main__":
    unittest.main()
