import base64
import datetime as dt
import io
import json
import subprocess
import tempfile
import unittest
from email.message import Message
from pathlib import Path

from gates.missed_deployments import app_client, resend_missed

ROOT = Path(__file__).resolve().parents[1]
NOW = dt.datetime(2027, 1, 1, 4, 7, tzinfo=dt.timezone.utc)


def at(minutes):
    return (NOW - dt.timedelta(minutes=minutes)).strftime("%Y-%m-%dT%H:%M:%SZ")


def notice(number, status, minutes, redelivery=False, **other):
    return {"id": number, "event": "workflow_job", "action": "waiting", "repository_id": 5, "status_code": status,
            "delivered_at": at(minutes), "redelivery": redelivery, **other}


class World:
    """One repository with one run; `pages` are the App's deliveries, newest first."""

    def __init__(self, *pages, age=60, reviewer="Owner", run_of=None):
        self.pages, self.age, self.reviewer, self.run_of = pages, age, reviewer, run_of or {}
        self.sent, self.read = [], 0

    def request(self, method, path):
        if path.startswith("/installation/repositories"):
            return {"repositories": [{"id": 5, "full_name": "acme/app"}, {"id": 6, "full_name": "acme/old", "archived": True}]}
        assert path.startswith("/repos/acme/app/actions/runs")
        if path.endswith("/pending_deployments"):
            return [{"reviewers": [{"type": "User", "reviewer": {"login": self.reviewer}}]}]
        return {"workflow_runs": [{"id": 9, "created_at": at(self.age)}]}

    def app(self, method, path):
        if method == "POST":
            self.sent.append(path)
            return {}, None
        if "?" in path:
            index = int(path.rsplit("page-", 1)[1]) if "page-" in path else 0
            self.read += 1
            more = index + 1 < len(self.pages)
            return self.pages[index], f"/app/hook/deliveries?page-{index + 1}" if more else None
        number = int(path.rsplit("/", 1)[1])
        return {"request": {"payload": {"workflow_job": {"run_id": self.run_of.get(number, 9)}}}}, None

    def check(self):
        return resend_missed(["acme"], "owner", lambda owner: self.request, self.app, NOW)


class MissedDeploymentTests(unittest.TestCase):
    def test_first_notice_is_sent_again_whatever_its_answer_was(self):
        for status in (502, 204, 202, 0):
            world = World([notice(1, status, 59)])
            line, failed = world.check()
            self.assertEqual((world.sent, failed), (["/app/hook/deliveries/1/attempts"], 0))
            self.assertIn(f"{status}), notices sent again: 1", line)
            self.assertNotIn("acme", line)

    def test_answered_repeat_is_enough_and_an_error_is_tried_three_times(self):
        first = notice(1, 502, 59)
        cases = (([notice(2, 202, 30, True), first], 0, 0), ([notice(2, 502, 30, True), first], 1, 0),
                 ([notice(4, 502, 1, True), notice(3, 502, 20, True), notice(2, 502, 30, True), first], 0, 1))
        for deliveries, sent, failed in cases:
            world = World(deliveries)
            self.assertEqual((world.check()[1], len(world.sent)), (failed, sent))

    def test_a_card_that_waits_for_seven_hours_is_moved_to_the_end_once(self):
        early = [notice(2, 202, 530, True), notice(1, 202, 560)]
        for age, later, sent in ((400, [], 0), (560, [], 1), (560, [notice(3, 202, 100, True)], 0),
                                 (560, [notice(3, 502, 100, True)], 1)):
            deliveries = later + ([notice(2, 202, 380, True), notice(1, 202, 399)] if age == 400 else early)
            world = World(deliveries, age=age)
            self.assertEqual((world.check()[1], len(world.sent)), (0, sent))

    def test_young_old_or_foreign_deployments_are_left_alone(self):
        for world in (World(age=5), World(age=3 * 24 * 60 + 1), World(reviewer="someone")):
            self.assertEqual(world.check(), ("Deployments waiting for the Owner: 0", 0))
            self.assertEqual(world.read, 0)

    def test_only_the_notice_of_this_run_counts_and_reading_stops_at_its_start(self):
        other = [notice(1, 502, 20), notice(2, 502, 21, action="queued"), notice(3, 502, 22, repository_id=7)]
        world = World(other, [notice(4, 502, 59), notice(5, 502, 61)], [notice(6, 502, 90)], run_of={1: 8})
        world.check()
        self.assertEqual((world.sent, world.read), (["/app/hook/deliveries/4/attempts"], 2))

    def test_a_notice_that_is_gone_is_reported_without_an_alarm(self):
        line, failed = World([]).check()
        self.assertEqual(failed, 0)
        self.assertIn("none", line)


class ClientTests(unittest.TestCase):
    def test_client_follows_the_link_header_and_accepts_an_empty_answer(self):
        seen = []

        def opener(request, timeout):
            seen.append((request.get_method(), request.full_url))
            response = io.BytesIO(b"" if request.get_method() == "POST" else b"[1]")
            response.headers = Message()
            response.headers["Link"] = '<https://api.github.com/app/hook/deliveries?cursor=v1_2>; rel="next"'
            return response

        app = app_client("token", opener)
        data, following = app("GET", "/app/hook/deliveries")
        self.assertEqual((data, following), ([1], "https://api.github.com/app/hook/deliveries?cursor=v1_2"))
        app("GET", following)
        self.assertEqual(app("POST", "/app/hook/deliveries/1/attempts")[0], {})
        self.assertEqual(seen[1], ("GET", following))

    def test_app_token_names_the_configured_app(self):
        with tempfile.TemporaryDirectory() as folder:
            key, config = Path(folder, "key.pem"), Path(folder, "config")
            subprocess.run(["openssl", "genrsa", "-out", key, "2048"], check=True, capture_output=True)
            config.write_text(f"AGENTOPS_COORDINATOR_APP_ID=42\nAGENTOPS_COORDINATOR_KEY={key}\n")
            token = subprocess.check_output(
                [str(ROOT / "bin" / "agentops-token"), "app-jwt", "coordinator"], text=True,
                env={"PATH": "/usr/bin:/bin", "HOME": folder, "AGENTOPS_CONFIG": str(config)}).strip()
        payload = token.split(".")[1]
        self.assertEqual(json.loads(base64.urlsafe_b64decode(payload + "=" * (-len(payload) % 4)))["iss"], "42")


if __name__ == "__main__":
    unittest.main()
