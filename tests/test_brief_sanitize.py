"""Unit tests for independent diff-brief sanitization and gateway request options."""

from __future__ import annotations

import importlib.machinery
import importlib.util
import io
import json
from pathlib import Path
import unittest
from unittest.mock import patch

from gates.brief_sanitize import sanitize_independent_brief

ROOT = Path(__file__).resolve().parents[1]


def _load_autoland():
    path = ROOT / "bin" / "agentops-autoland"
    loader = importlib.machinery.SourceFileLoader("agentops_autoland_brief_test", str(path))
    spec = importlib.util.spec_from_loader(loader.name, loader)
    mod = importlib.util.module_from_spec(spec)
    loader.exec_module(mod)
    return mod


class BriefSanitizeTests(unittest.TestCase):
    def test_strips_think_tags_and_leading_punctuation(self) -> None:
        raw = "<think>internal english reasoning</think>\n。 - 新增文档检查；仅改规则可一键回滚"
        self.assertEqual(
            sanitize_independent_brief(raw, zh=True),
            "新增文档检查；仅改规则可一键回滚",
        )
        truncated = "新增文档检查；风险可控<think>unclosed tail"
        self.assertEqual(
            sanitize_independent_brief(truncated, zh=True),
            "新增文档检查；风险可控",
        )

    def test_rejects_english_only_fragment_in_zh_mode_but_allows_en(self) -> None:
        fragment = '-only code, "Pure offline functions with zero external'
        self.assertEqual(sanitize_independent_brief(fragment, zh=True), "")
        self.assertEqual(
            sanitize_independent_brief("Tightens risk check; low risk", zh=False),
            "Tightens risk check; low risk",
        )

    def test_gateway_request_disables_thinking_and_raises_max_tokens(self) -> None:
        al = _load_autoland()
        seen_bodies: list[dict] = []

        class _Resp(io.BytesIO):
            status = 200

            def __enter__(self):
                return self

            def __exit__(self, *args):
                return False

        def fake_urlopen(req, timeout=15):
            seen_bodies.append(json.loads(req.data.decode("utf-8")))
            payload = {"choices": [{"message": {"content": "新增离线研究模块；仅离线不影响实盘"}}]}
            return _Resp(json.dumps(payload).encode("utf-8"))

        coord = al.Coordinator(
            {
                "AGENTOPS_OWNERS": "acme",
                "AGENTOPS_TELEGRAM_LOCALE": "zh",
                "AI_GATEWAY_URL": "https://gateway.example.invalid",
                "AI_GATEWAY_TOKEN": "synthetic-token",
            }
        )
        with patch.object(al.urllib.request, "urlopen", side_effect=fake_urlopen):
            brief = coord.generate_independent_brief(
                "acme/repo",
                1,
                "changes sensitive path",
                [{"filename": "a.py", "status": "added", "additions": 10, "deletions": 0, "patch": "+x = 1"}],
            )
        self.assertEqual(brief, "新增离线研究模块；仅离线不影响实盘")
        self.assertEqual(len(seen_bodies), 1)
        self.assertEqual(seen_bodies[0]["max_tokens"], 800)
        self.assertEqual(seen_bodies[0]["thinking"], {"type": "disabled"})


if __name__ == "__main__":
    unittest.main()
