"""The scheduled reports survive a network hiccup and read a bounded number of pull requests."""
import io
import json
import unittest
import urllib.error
import urllib.request

from gates.github_read import audit_candidates, read_json


class Response(io.BytesIO):
    status, headers = 200, {"Link": "next"}


class ReadJsonTests(unittest.TestCase):
    def read(self, outcomes, method="GET"):
        calls = []

        def opener(req, timeout):
            calls.append(timeout)
            outcome = outcomes[len(calls) - 1]
            if isinstance(outcome, Exception):
                raise outcome
            return Response(json.dumps(outcome).encode())

        req = urllib.request.Request("https://api.example.test", method=method)
        try:
            return read_json(req, sleep=lambda _: None, opener=opener), len(calls)
        except Exception as err:
            return type(err), len(calls)

    def test_a_timeout_or_server_error_is_tried_again(self):
        bad_gateway = urllib.error.HTTPError("", 502, "", {}, io.BytesIO())
        self.assertEqual(self.read([TimeoutError(), bad_gateway, {"ok": 1}]), ((200, {"ok": 1}, "next"), 3))
        self.assertEqual(self.read([TimeoutError()] * 3), (TimeoutError, 3))

    def test_a_refusal_and_a_write_are_not_repeated(self):
        self.assertEqual(self.read([urllib.error.HTTPError("", 404, "", {}, io.BytesIO())]), (urllib.error.HTTPError, 1))
        self.assertEqual(self.read([TimeoutError()], method="POST"), (TimeoutError, 1))


class CandidateTests(unittest.TestCase):
    def test_a_stable_subset_without_owner_approved_merges(self):
        found = [{"repository_url": "r", "number": n, "labels": [{"name": "owner-approved"}] if n % 2 else []} for n in range(400)]
        first = audit_candidates(found, seed="2027-01", limit=60)
        self.assertEqual(len(first), 60)
        self.assertTrue(all(it["number"] % 2 == 0 for it in first))
        self.assertEqual(first, audit_candidates(list(reversed(found)), seed="2027-01", limit=60))
        self.assertNotEqual(first, audit_candidates(found, seed="2027-02", limit=60))
        self.assertEqual(len(audit_candidates(found[:10], seed="x", limit=60)), 5)


if __name__ == "__main__":
    unittest.main()
