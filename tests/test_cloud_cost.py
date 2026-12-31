"""Offline tests for gates/cloud_cost.py."""
import datetime as dt
import io
import json
import unittest

from gates.cloud_cost import cloud_cost_lines, periods, read_cost

ENV = {"BILLING_TABLE": "acme-billing.export.gcp_billing_export_v1_0000AA_0000BB_0000CC"}
DAY = dt.date(2027, 1, 11)


def lines(costs):
    return cloud_cost_lines(costs, configured=True, zh=True)


class CloudCostTests(unittest.TestCase):
    def test_periods_have_the_same_length(self):
        self.assertEqual([d.isoformat() for d in periods(DAY).values()],
                         ["2027-01-01", "2027-01-10", "2026-12-01", "2026-12-10"])
        self.assertEqual([d.isoformat() for d in periods(dt.date(2027, 3, 1)).values()],
                         ["2027-02-01", "2027-02-28", "2027-01-01", "2027-01-28"])
        self.assertEqual(periods(dt.date(2027, 4, 1))["last_before"], dt.date(2027, 2, 28))

    def test_both_limits_must_be_exceeded(self):
        self.assertEqual(lines([("a", 14, 10)]), [])  # 40 percent, but only 4 dollars
        self.assertEqual(lines([("a", 110, 100)]), [])  # 10 dollars, but only 10 percent
        self.assertEqual(lines([("a", 18, 9), ("b", 2, 3)]), [
            "谷歌云费用上涨：本月到昨天 $20.00，上月同期 $12.00", "涨得最多：a +$9.00"])

    def test_reads_rows_and_reports_a_gap(self):
        sent = []

        def opener(request, timeout):
            sent.append(json.loads(request.data))
            return io.BytesIO(json.dumps({"jobComplete": True, "rows": [
                {"f": [{"v": "a"}, {"v": "1.5"}, {"v": None}]}]}).encode())

        self.assertEqual(read_cost(DAY, ENV, opener, lambda: "t"), [("a", 1.5, 0.0)])
        self.assertIn("maximumBytesBilled", sent[0])

        def broken(request, timeout):
            raise OSError("down")

        self.assertIsNone(read_cost(DAY, ENV, broken, lambda: "t"))
        self.assertEqual(lines(None), ["谷歌云费用：这次没有读到"])
        self.assertEqual(lines([]), ["谷歌云费用：这次没有读到"])

    def test_nothing_configured_is_silent_and_a_strange_table_is_refused(self):
        self.assertEqual(cloud_cost_lines(None, configured=False, zh=True), [])
        self.assertIsNone(read_cost(DAY, {**ENV, "BILLING_TABLE": "x` UNION ALL SELECT"}, None, self.fail))
        self.assertIsNone(read_cost(DAY, ENV, None, lambda: ""))


if __name__ == "__main__":
    unittest.main()
