"""Offline tests for gates/ai_cost.py."""
import io
import json
import unittest
import urllib.error

from gates.ai_cost import cost_lines, read_week

ENV = {"AI_GATEWAY_URL": "https://gw.test/", "AI_GATEWAY_TOKEN": "t"}
WEEK = {"total_usd": 1.234, "previous_total_usd": 0.5, "callers": [
    {"caller": "a", "cost_usd": 0.1}, {"caller": "b", "cost_usd": 1.0}, {"caller": "c", "cost_usd": 0.001},
    {"caller": "d", "cost_usd": 0.07}, {"caller": "e", "cost_usd": 0.06}]}


def answering(body):
    return lambda request, timeout: io.BytesIO(body)


class AiCostTest(unittest.TestCase):
    def test_reads_the_usage_endpoint_with_the_token(self):
        seen = []

        def opener(request, timeout):
            seen.append((request.full_url, request.get_header("Authorization")))
            return io.BytesIO(json.dumps(WEEK).encode())

        self.assertEqual(read_week(ENV, opener), WEEK)
        self.assertEqual(seen, [("https://gw.test/v1/usage", "Bearer t")])

    def test_any_failure_is_none(self):
        def refused(request, timeout):
            raise urllib.error.HTTPError(request.full_url, 403, "no", {}, None)

        self.assertIsNone(read_week(ENV, refused))
        for body in (b"no json", b"{}", b"[]", b'{"total_usd": 1, "previous_total_usd": null, "callers": []}'):
            self.assertIsNone(read_week(ENV, answering(body)))
        for env in ({}, {**ENV, "AI_GATEWAY_TOKEN": ""}, {**ENV, "AI_GATEWAY_URL": "http://gw.test"}):
            self.assertIsNone(read_week(env, refused))

    def test_lines(self):
        self.assertEqual(cost_lines(WEEK, zh=True), ["AI 费用：$1.23（前一周 $0.50）", "最多：b $1.00、a $0.10、d $0.07"])
        self.assertEqual(cost_lines({**WEEK, "callers": []}, zh=False), ["AI cost: $1.23 (week before $0.50)"])
        self.assertEqual(cost_lines(None, zh=True), ["AI 费用：这次没有读到"])


if __name__ == "__main__":
    unittest.main()
