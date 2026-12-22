"""Offline tests for bin/agentops-autoland independent diff brief payload."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
_loader = importlib.machinery.SourceFileLoader("autoland_brief", str(ROOT / "bin/agentops-autoland"))
_spec = importlib.util.spec_from_loader("autoland_brief", _loader)
al = importlib.util.module_from_spec(_spec)
_loader.exec_module(al)


class _FakeResp:
    status = 200

    def __init__(self, content: str):
        self._raw = json.dumps({"choices": [{"message": {"content": content}}]}).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


class IndependentBriefPayloadTests(unittest.TestCase):
    def test_deepseek_model_and_host_disable_thinking_and_use_flash_default(self):
        captured: list[dict] = []

        def fake_urlopen(req, timeout=15):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp("更新部署策略；涉及生产边界；已测")

        coord = al.Coordinator({
            "AGENTOPS_OWNERS": "acme",
            "AGENTOPS_TELEGRAM_LOCALE": "zh",
            "AGENTOPS_BRIEF_API_URL": "https://api.deepseek.com/v1/chat/completions",
            "AGENTOPS_BRIEF_API_KEY": "test-key",
        })
        self.assertEqual(coord.brief_model, "deepseek-flash")
        with mock.patch.object(al.urllib.request, "urlopen", side_effect=fake_urlopen):
            out = coord.generate_independent_brief("acme/app", 9, "owner path", [{"filename": "a.py", "patch": "+x"}])
        self.assertEqual(out, "更新部署策略；涉及生产边界；已测")
        self.assertEqual(captured[0]["model"], "deepseek-flash")
        self.assertEqual(captured[0]["max_tokens"], 800)
        self.assertEqual(captured[0]["thinking"], {"type": "disabled"})

    def test_non_deepseek_endpoint_omits_deepseek_thinking_field(self):
        captured: list[dict] = []

        def fake_urlopen(req, timeout=15):
            captured.append(json.loads(req.data.decode("utf-8")))
            return _FakeResp("Adjusted routing; low risk; tested")

        coord = al.Coordinator({
            "AGENTOPS_OWNERS": "acme",
            "AGENTOPS_BRIEF_API_URL": "https://api.openai.com/v1/chat/completions",
            "AGENTOPS_BRIEF_MODEL": "gpt-4.1-mini",
            "AGENTOPS_BRIEF_API_KEY": "test-key",
        })
        with mock.patch.object(al.urllib.request, "urlopen", side_effect=fake_urlopen):
            out = coord.generate_independent_brief("acme/app", 9, "owner path", [{"filename": "a.py", "patch": "+x"}])
        self.assertEqual(out, "Adjusted routing; low risk; tested")
        self.assertNotIn("thinking", captured[0])
        self.assertIn("CodeGovernanceLab", captured[0]["messages"][0]["content"])
        self.assertIn("AiTaskService", captured[0]["messages"][0]["content"])

    def test_prefers_central_ai_gateway_and_keeps_private_code_from_deepseek(self):
        captured: list[tuple[str, str, dict]] = []

        def fake_urlopen(req, timeout=15):
            captured.append((req.full_url, req.get_header("Authorization"), json.loads(req.data.decode("utf-8"))))
            return _FakeResp("Gateway brief; low risk")

        coord = al.Coordinator({
            "AGENTOPS_OWNERS": "acme",
            "AI_GATEWAY_URL": "https://gateway.example.invalid/",
            "AI_GATEWAY_TOKEN": "jwt-gateway-token",
            "AGENTOPS_BRIEF_API_URL": "https://api.deepseek.com/v1/chat/completions",
            "AGENTOPS_BRIEF_API_KEY": "legacy-key",
        })
        with mock.patch.object(al.urllib.request, "urlopen", side_effect=fake_urlopen):
            out = coord.generate_independent_brief("acme/app", 9, "owner path", [{"filename": "a.py", "patch": "+x"}])
        self.assertEqual(out, "Gateway brief; low risk")
        self.assertEqual(captured[0][0], "https://gateway.example.invalid/v1/chat/completions")
        self.assertEqual(captured[0][1], "Bearer jwt-gateway-token")
        self.assertEqual(captured[0][2]["model"], "cheap_text")
        self.assertIs(captured[0][2]["stream"], False)
        self.assertNotIn("scenario", captured[0][2])
        for pull, scenario in (
            ({"base": {"repo": {"private": False}}}, "brief"), ({"base": {"repo": {"private": True}}}, "cheap_text"),
            ({"base": {"repo": {}}}, "cheap_text"), ({}, "cheap_text"), (None, "cheap_text"),
        ):
            self.assertEqual(al.brief_scenario(pull), scenario)

    def test_load_config_passes_through_ai_gateway_env(self):
        env = {
            "AGENTOPS_CONFIG": "/nonexistent/agentops/config",
            "AGENTOPS_OWNERS": "acme",
            "AI_GATEWAY_URL": "https://gateway.example.invalid",
            "AI_GATEWAY_TOKEN": "jwt-gateway-token",
        }
        with mock.patch.dict(al.os.environ, env, clear=True):
            cfg = al.load_config()
        self.assertEqual(cfg.get("AI_GATEWAY_URL"), "https://gateway.example.invalid")
        self.assertEqual(cfg.get("AI_GATEWAY_TOKEN"), "jwt-gateway-token")


if __name__ == "__main__":
    unittest.main()
