"""The daily notice that the autofix job cannot work."""
from __future__ import annotations

import datetime as dt
import unittest

from gates.autofix_pause import pause_message

MONDAY = dt.datetime(2030, 1, 7, 1, tzinfo=dt.timezone.utc)
QUOTA = "Builder autofix paused: AI gateway `coding_agent` unavailable (quota used up); no pull request claimed."


def api(now, before):
    """GitHub answers when the newest run and the newest run of the day before carry these notices."""
    def get(path):
        if "/workflows/" in path:
            note = before if "&created=" in path else now
            return {"workflow_runs": [] if note is None else [{"id": 2 if "&created=" in path else 1}]}
        if path.endswith("/jobs"):
            return {"jobs": [{"id": 10 * int(path.split("/")[-2])}]}
        return [{"message": now if "/10/" in path else before}]
    return get


class AutofixPauseTests(unittest.TestCase):
    def message(self, now, before, day=1, zh=False):
        return pause_message(api(now, before), "acme/ops", MONDAY + dt.timedelta(days=day), zh=zh)

    def test_first_day_and_mondays_only(self):
        self.assertIn("quota used up", self.message(QUOTA, "done"))
        self.assertIn("quota used up", self.message(QUOTA, None))
        self.assertEqual(self.message(QUOTA, QUOTA), "")
        self.assertIn("quota used up", self.message(QUOTA, QUOTA, day=0))

    def test_silent_while_it_works(self):
        self.assertEqual(self.message("done", QUOTA, day=0), "")
        self.assertEqual(self.message(None, None, day=0), "")

    def test_chinese_text_names_the_reason(self):
        self.assertIn("额度用完", self.message(QUOTA, "done", zh=True))
        self.assertIn("HTTP 502", self.message(QUOTA.replace("quota used up", "HTTP 502"), "done", zh=True))


if __name__ == "__main__":
    unittest.main()
