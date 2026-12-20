import unittest

from gates.notification_tier import privileged_workflow_reason


DIGEST = "0123456789abcdef" * 4


class DockerPinTests(unittest.TestCase):
    def test_full_digest_is_pinned(self):
        workflow = f"permissions: read-all\n- uses: docker://image@sha256:{DIGEST}"
        self.assertEqual(privileged_workflow_reason(workflow), "")

    def test_invalid_or_missing_digest_is_unpinned(self):
        for suffix in (
            "@sha256:abc",
            "@sha256:" + DIGEST.upper(),
            "@sha256:" + DIGEST[:-1],
            "@sha256:" + DIGEST + "0",
            "@sha256:" + DIGEST[:-1] + "g",
            "@sha256:" + DIGEST + ":tag",
            ":latest",
            "@sha256:",
        ):
            with self.subTest(suffix=suffix):
                ref = "docker://image" + suffix
                workflow = f"permissions: read-all\n- uses: {ref}"
                self.assertEqual(privileged_workflow_reason(workflow), f"unpinned uses: {ref}")

    def test_valid_image_does_not_mask_malformed_image(self):
        bad_ref = "docker://other@sha256:abc"
        workflow = (
            "permissions: read-all\n"
            f"- uses: docker://image@sha256:{DIGEST}\n"
            f"- uses: {bad_ref}\n"
        )
        self.assertEqual(privileged_workflow_reason(workflow), f"unpinned uses: {bad_ref}")
