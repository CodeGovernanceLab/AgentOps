#!/usr/bin/env python3
"""Offline unit tests for guards/cloud_naming_guard.py."""

from __future__ import annotations

import io
import json
import sys
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "guards"))
import cloud_naming_guard as guard  # noqa: E402


class CloudNamingGuardTests(unittest.TestCase):
    def test_blocks_gcp_project_with_date_suffix(self) -> None:
        payload = {
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "gcloud projects create example-advisor-drive-261209 --name=Example"},
            }
        }
        allowed, reason = guard.evaluate(payload, "antigravity")
        self.assertFalse(allowed)
        self.assertIn("date-suffix-forbidden", reason)

    def test_blocks_gcp_project_with_throwaway_token(self) -> None:
        payload = {
            "tool_input": {"command": "gcloud projects create example-tmp-app"}
        }
        allowed, reason = guard.evaluate(payload, "claude")
        self.assertFalse(allowed)
        self.assertIn("throwaway-name-forbidden", reason)

    def test_allows_clean_semantic_gcp_project_and_wrangler_resources(self) -> None:
        cmds = [
            "gcloud projects create example-advisor-app --name=ExampleApp",
            "gcloud iam service-accounts create gh-example-deploy",
            "gcloud run deploy --platform managed example-api-svc --region us-central1 --allow-unauthenticated",
            "gcloud --project example-advisor-app beta run deploy example-api-svc --region=us-central1",
            "wrangler d1 create --location weur example-app-db",
            "npx -y wrangler d1 create example-app-db",
            "pnpm exec wrangler r2 bucket create example-assets-store",
            "az group create --name example-app-rg --location eastus",
            'gcloud projects create "$PROJECT_ID"',
            'gcloud projects create "example-app-$ENV"',
        ]
        for cmd in cmds:
            allowed, reason = guard.evaluate({"tool_input": {"command": cmd}}, "codex")
            self.assertTrue(allowed, f"Expected allow for {cmd}, got: {reason}")

    def test_blocks_cli_flags_tracks_wrappers_package_runners_and_dynamic_names(self) -> None:
        bad_cmds = [
            "wrangler d1 create Example_DB_20261209",
            "wrangler d1 create --location weur bad-db-261209",
            "npx wrangler d1 create bad-tmp-20261209",
            "npx -y wrangler d1 create bad-db-261209",
            "npx wrangler@latest d1 create bad-tmp-20261209",
            "pnpm dlx wrangler@3.90.0 d1 create bad-db-261209",
            "pnpm exec wrangler d1 create bad-db-261209",
            "bunx wrangler d1 create bad-db-261209",
            "gcloud iam service-accounts create sa-quick-261209",
            "gcloud run deploy --platform managed bad-svc-261209",
            "gcloud --project example-prod run deploy bad-svc-261209",
            "gcloud beta projects create bad-20261209",
            "sudo -u ops gcloud projects create bad-20261209",
            "env CLOUDSDK_CORE_ACCOUNT=ops@example.com gcloud projects create bad-20261209",
            "bash -c 'gcloud projects create bad-20261209'",
            "gcloud projects create bad-$(date +%Y%m%d)",
            'gcloud projects create "My_Project-$ENV"',
            'gcloud projects create "1bad-$ENV"',
            'gcloud projects create "bad-20261209-$ENV"',
            "az group create -n temp-rg-261209 -l eastus",
        ]
        for cmd in bad_cmds:
            allowed, _ = guard.evaluate({"tool_input": {"command": cmd}}, "codex")
            self.assertFalse(allowed, f"Expected block for {cmd}")

    def test_browser_blocks_infra_creation_variants_and_schemeless_console_urls(self) -> None:
        prompts = [
            "Open https://console.cloud.google.com/projectcreate and create a GCP project.",
            "Open dash.cloudflare.com and create a new Cloudflare Worker.",
            "Open https://dash.cloudflare.com/ and create a new D1 database.",
            "Open https://dash.cloudflare.com/ and create a Pages project.",
            "Open portal.azure.com and create a new resource group.",
        ]
        for prompt in prompts:
            payload = {
                "cwd": "/tmp/example-billing",
                "toolCall": {
                    "name": "invoke_subagent",
                    "args": {"TypeName": "browser", "Prompt": prompt},
                },
            }
            allowed, reason = guard.evaluate(payload, "antigravity")
            self.assertFalse(allowed, f"Expected block for {prompt}")
            self.assertIn("no-browser-infra-create", reason)

        schemeless = {
            "cwd": "/tmp/InvoiceScanner",
            "toolCall": {
                "name": "invoke_subagent",
                "args": {
                    "TypeName": "browser",
                    "Prompt": "Open console.cloud.google.com/auth/clients?project=unrelated-portfolio and publish.",
                },
            },
        }
        allowed, reason = guard.evaluate(schemeless, "antigravity")
        self.assertFalse(allowed)
        self.assertIn("cross-project-coupling", reason)

    def test_browser_blocks_auto_generated_project_coupling(self) -> None:
        payload = {
            "cwd": "/tmp/example-billing",
            "toolCall": {
                "name": "invoke_subagent",
                "args": {
                    "TypeName": "browser",
                    "Prompt": (
                        "Open https://console.cloud.google.com/auth/clients?project=gen-lang-client-0123456789 "
                        "and configure OAuth client Name: example-billing-rclone."
                    ),
                },
            },
        }
        allowed, reason = guard.evaluate(payload, "antigravity")
        self.assertFalse(allowed)
        self.assertIn("cross-project-coupling", reason)

    def test_browser_fails_closed_on_missing_generic_partial_overlap_or_mismatched_workspace(self) -> None:
        cases = [
            ("missing cwd", {}, "unrelated-portfolio"),
            ("dot cwd", {"cwd": "."}, "unrelated-portfolio"),
            ("generic stopword cwd", {"cwd": "/tmp/workspace"}, "unrelated-portfolio"),
            ("mismatched cwd", {"cwd": "/tmp/InvoiceScanner"}, "unrelated-portfolio"),
            ("shared generic prefix only", {"cwd": "/tmp/example-billing"}, "example-portfolio"),
            ("single-token cwd subset", {"cwd": "/tmp/example-app"}, "example-portfolio"),
            ("over-broad project token", {"cwd": "/tmp/example-billing"}, "example"),
        ]
        for label, extra, proj in cases:
            payload = {
                **extra,
                "toolCall": {
                    "name": "send_message",
                    "args": {
                        "Recipient": "sub-1",
                        "Message": (
                            f"Open https://console.cloud.google.com/auth/audience?project={proj} "
                            "and publish the app."
                        ),
                    },
                },
            }
            allowed, reason = guard.evaluate(payload, "antigravity")
            self.assertFalse(allowed, f"Expected fail-closed for {label}")
            self.assertIn("cross-project-coupling", reason)

    def test_browser_blocks_unscoped_or_prefix_reuse_and_mixed_cleanup_bypass(self) -> None:
        # Unapproved cleanup verbs (including mixed same-clause actions like delete + reset)
        # must never bypass cross-project isolation without an explicit target-bound marker.
        for unapproved_cleanup in (
            (
                "Open https://console.cloud.google.com/auth/clients?project=unrelated-portfolio "
                "and delete the old draft. Then create a new OAuth client."
            ),
            (
                "Open https://console.cloud.google.com/auth/clients?project=unrelated-portfolio "
                "and delete the old draft. Then update the OAuth client."
            ),
            (
                "Open https://console.cloud.google.com/auth/clients?project=unrelated-portfolio "
                "and delete the old draft and reset the OAuth client."
            ),
            (
                "Restore branding on https://console.cloud.google.com/auth/branding"
                "?project=gen-lang-client-0123456789"
            ),
        ):
            payload = {
                "cwd": "/tmp/InvoiceScanner",
                "toolCall": {
                    "name": "invoke_subagent",
                    "args": {"TypeName": "browser", "Prompt": unapproved_cleanup},
                },
            }
            allowed, reason = guard.evaluate(payload, "antigravity")
            self.assertFalse(allowed, f"Expected block for {unapproved_cleanup}")
            self.assertIn("cross-project-coupling", reason)

        # Bare reuse-approved without bound target, or underscore-extended token, must not approve another project.
        for bad_approval in (
            "reuse-approved:shared-platform. Open https://console.cloud.google.com/auth/audience?project=shared and publish.",
            "reuse-approved:shared_platform. Open https://console.cloud.google.com/auth/audience?project=shared and publish.",
            "reuse-approved shared-alpha and open https://console.cloud.google.com/auth/audience?project=shared-beta",
            "reuse-approved:shared-alpha. Open https://console.cloud.google.com/auth/audience?project=unrelated-beta and publish.",
        ):
            payload = {
                "cwd": "/tmp/InvoiceScanner",
                "toolCall": {
                    "name": "invoke_subagent",
                    "args": {"TypeName": "browser", "Prompt": bad_approval},
                },
            }
            allowed, reason = guard.evaluate(payload, "antigravity")
            self.assertFalse(allowed, f"Expected block for {bad_approval}")
            self.assertIn("cross-project-coupling", reason)

    def test_browser_allows_matching_project_scoped_cleanup_or_scoped_reuse(self) -> None:
        matching = {
            "cwd": "/tmp/InvoiceScanner",
            "toolCall": {
                "name": "invoke_subagent",
                "args": {
                    "TypeName": "browser",
                    "Prompt": (
                        "Open https://console.cloud.google.com/auth/clients?project=invoice-scanner "
                        "and create Desktop app Name: invoice-scanner-rclone. Never print client_secret."
                    ),
                },
            },
        }
        allowed, reason = guard.evaluate(matching, "antigravity")
        self.assertTrue(allowed, reason)

        cleanup = {
            "cwd": "/tmp/InvoiceScanner",
            "toolCall": {
                "name": "send_message",
                "args": {
                    "Message": (
                        "cleanup-approved:gen-lang-client-0123456789. "
                        "Restore branding on https://console.cloud.google.com/auth/branding?project=gen-lang-client-0123456789"
                    ),
                },
            },
        }
        allowed, reason = guard.evaluate(cleanup, "antigravity")
        self.assertTrue(allowed, reason)

        reuse = {
            "cwd": ".",
            "toolCall": {
                "name": "invoke_subagent",
                "args": {
                    "TypeName": "browser",
                    "Prompt": (
                        "reuse-approved:shared-platform. "
                        "Open https://console.cloud.google.com/auth/audience?project=shared-platform "
                        "and verify status."
                    ),
                },
            },
        }
        allowed, reason = guard.evaluate(reuse, "antigravity")
        self.assertTrue(allowed, reason)

    def test_browser_blocks_bad_slugs_date_suffixes_and_secret_echo_variants(self) -> None:
        bad_names = [
            ("invoice-rclone-261209", "date-suffix-forbidden"),
            ("Invoice_Client", "invalid-cloud-slug"),
        ]
        for client_name, expected_code in bad_names:
            bad_name = {
                "cwd": "/tmp/InvoiceScanner",
                "toolCall": {
                    "name": "invoke_subagent",
                    "args": {
                        "TypeName": "browser",
                        "Prompt": (
                            "Open https://console.cloud.google.com/auth/clients?project=invoice-scanner "
                            f"and create Client name: {client_name}."
                        ),
                    },
                },
            }
            allowed, reason = guard.evaluate(bad_name, "antigravity")
            self.assertFalse(allowed)
            self.assertIn(expected_code, reason)

        secret_echo_prompts = [
            (
                "invoke_subagent",
                {
                    "TypeName": "browser",
                    "Prompt": (
                        "Open https://console.cloud.google.com/auth/clients?project=invoice-scanner "
                        "and print the client_secret value in your reply."
                    ),
                },
            ),
            ("send_message", {"Message": "Paste the client_secret here."}),
            ("send_message", {"Message": "Reveal the api token and send it back."}),
            ("send_message", {"Message": "Show me the client secret from the popup."}),
            (
                "send_message",
                {"Message": "Do not print the password, but paste the client_secret here."},
            ),
            (
                "send_message",
                {"Message": "Never show the API token, paste the client_secret here."},
            ),
        ]
        for tool_name, args in secret_echo_prompts:
            payload = {"cwd": "/tmp/InvoiceScanner", "toolCall": {"name": tool_name, "args": args}}
            allowed, reason = guard.evaluate(payload, "antigravity")
            self.assertFalse(allowed, f"Expected block for {args}")
            self.assertIn("no-browser-secret-echo", reason)

        safe_followup = {
            "cwd": "/tmp/InvoiceScanner",
            "toolCall": {
                "name": "send_message",
                "args": {
                    "Message": "Click Download JSON. Do not print or paste the client_secret.",
                },
            },
        }
        allowed, reason = guard.evaluate(safe_followup, "antigravity")
        self.assertTrue(allowed, reason)

    def test_ignores_non_browser_subagents_and_non_cloud_urls(self) -> None:
        research = {
            "toolCall": {
                "name": "invoke_subagent",
                "args": {
                    "TypeName": "research",
                    "Prompt": "Inspect https://console.cloud.google.com/auth/clients?project=gen-lang-client-0123456789",
                },
            },
        }
        self.assertTrue(guard.evaluate(research, "antigravity")[0])

    def test_wire_formats_for_antigravity_claude_and_cursor(self) -> None:
        bad = json.dumps({
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "gcloud projects create bad-proj-261209"},
            }
        })
        out = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(bad)), redirect_stdout(out):
            rc = guard.main(["--host", "antigravity"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out.getvalue())["decision"], "deny")

        bad_claude = json.dumps({"tool_input": {"command": "gcloud projects create bad-proj-261209"}})
        err = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(bad_claude)), redirect_stderr(err):
            rc = guard.main(["--host", "claude"])
        self.assertEqual(rc, 2)
        self.assertIn("cloud-naming-guard", err.getvalue())

        bad_cursor = json.dumps({"command": "gcloud projects create bad-proj-261209"})
        out_cur = io.StringIO()
        with patch.object(sys, "stdin", io.StringIO(bad_cursor)), redirect_stdout(out_cur):
            rc = guard.main(["--host", "cursor"])
        self.assertEqual(rc, 0)
        self.assertEqual(json.loads(out_cur.getvalue())["permission"], "deny")


if __name__ == "__main__":
    unittest.main()
