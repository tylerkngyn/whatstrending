import unittest
from datetime import datetime, timedelta, timezone
from threading import Condition
from unittest.mock import Mock

from daily import DailyReports


class Scan:
    def __init__(self):
        self.condition = Condition()
        self.event = ("progress", dict(stage="Downloading", count=1, total=10, unit="bytes"))


class DailyReportsTests(unittest.TestCase):
    def setUp(self):
        self.clock = datetime(2026, 11, 30, 15, tzinfo=timezone.utc)
        self.reports = {}
        self.scans = []
        self.mail = Mock(enabled=True)

        def lookup(day, latest=False):
            key = day.isoformat()
            eligible = [day for day in self.reports if day <= key]
            return self.reports.get(max(eligible)) if latest and eligible else self.reports.get(key)

        def start(day, limit):
            self.assertEqual(limit, 100)
            scan = Scan()
            self.scans.append((day, scan))
            return scan

        self.daily = DailyReports(lookup, start, self.mail, now=lambda: self.clock, retry=900)

    def report(self, day):
        report = dict(date=day, by_excess_views=[dict(article="Topic")])
        self.reports[day] = report
        return report

    def test_prepares_yesterday_without_visitors_and_deduplicates_work(self):
        self.daily.tick()
        self.daily.tick()
        self.assertEqual(len(self.scans), 1)
        self.assertEqual(self.scans[0][0].isoformat(), "2026-11-29")
        self.assertTrue(self.daily.status()["updating"])
        self.assertEqual(self.daily.status()["progress"]["stage"], "Downloading")
        self.mail.send_digest.assert_not_called()
        self.assertEqual(self.mail.retry_pending.call_count, 2)

    def test_delayed_source_keeps_previous_report_and_backs_off(self):
        self.report("2026-11-28")
        self.daily.tick()
        self.scans[0][1].event = ("failed", "Source unavailable")
        self.daily.tick()
        self.assertEqual(self.daily.status()["report"]["date"], "2026-11-28")
        self.assertIn("retry automatically", self.daily.status()["message"])
        self.clock += timedelta(seconds=899)
        self.daily.tick()
        self.assertEqual(len(self.scans), 1)
        self.clock += timedelta(seconds=1)
        self.daily.tick()
        self.assertEqual(len(self.scans), 2)

    def test_finished_report_is_used_and_sent_only_after_completion(self):
        self.daily.tick()
        report = self.report("2026-11-29")
        self.scans[0][1].event = ("report", report)
        self.daily.tick()
        self.assertFalse(self.daily.status()["updating"])
        self.assertEqual(self.daily.status()["message"], "")
        self.mail.send_digest.assert_called_once_with(report)
        self.assertEqual(len(self.scans), 1)

    def test_rollover_uses_utc_and_does_not_send_an_old_report(self):
        self.report("2026-11-29")
        self.daily.tick()
        self.mail.reset_mock()
        self.clock = datetime(2026, 11, 30, 19, tzinfo=timezone(timedelta(hours=-5)))
        self.daily.tick()
        status = self.daily.status()
        self.assertEqual(status["target_date"], "2026-11-30")
        self.assertEqual(status["report"]["date"], "2026-11-29")
        self.assertTrue(status["updating"])
        self.mail.send_digest.assert_not_called()

    def test_restart_reuses_cached_report_and_services_new_subscribers(self):
        report = self.report("2026-11-29")
        self.daily.tick()
        self.daily.tick()
        self.assertEqual(self.scans, [])
        self.assertEqual(self.mail.send_digest.call_count, 2)
        self.mail.send_digest.assert_called_with(report)

    def test_future_reports_are_not_shown_as_yesterday(self):
        self.report("2026-12-01")
        self.assertIsNone(self.daily.status()["report"])


if __name__ == "__main__":
    unittest.main()
