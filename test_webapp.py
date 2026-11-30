import json
import re
import sqlite3
import tempfile
import threading
import unittest
from contextlib import closing
from datetime import datetime, timezone
from http.server import ThreadingHTTPServer
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlencode, urlsplit
from urllib.request import Request, urlopen
from unittest.mock import Mock, patch

import webapp
from daily import DailyReports
from subscriptions import MailingList


class WebappTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.cache = Path(self.temp.name)
        self.sent = []
        self.now = datetime(2026, 11, 30, 15, tzinfo=timezone.utc)
        self.mail = MailingList(self.cache, environ={
            "RESEND_API_KEY": "test-key-never-sent",
            "WIKITRENDS_FROM_EMAIL": "WikiTrends <digest@example.com>",
            "WIKITRENDS_PUBLIC_URL": "https://example.com",
        }, transport=lambda payload, key: self.sent.append((payload, key)) or "fake-provider-id",
            clock=lambda: self.now.timestamp())
        self.scan = Mock()
        self.report = dict(date="2026-11-29", by_excess_views=[dict(
            article="A topic", url="https://en.wikipedia.org/wiki/A_topic", views=5000,
            baseline=1000, excess_views=4000, multiplier=5, traffic_rank=1)])
        self.daily = DailyReports(lambda day, latest=False: self.report, self.scan, self.mail, now=lambda: self.now)
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), webapp.Dashboard)
        self.server.mailing_list = self.mail
        self.server.daily = self.daily
        self.server.signup_limiter = webapp.SignupLimiter()
        self.logs = []
        self.log_patch = patch.object(webapp.Dashboard, "log_message", lambda handler, fmt, *args: self.logs.append(fmt % args))
        self.log_patch.start()
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs=dict(poll_interval=.01), daemon=True)
        self.thread.start()
        self.base = f"http://127.0.0.1:{self.server.server_port}"

    def tearDown(self):
        self.server.shutdown()
        self.thread.join()
        self.server.server_close()
        self.log_patch.stop()
        self.temp.cleanup()

    def request(self, path, data=None, content_type=None, origin=None):
        headers = {}
        if content_type:
            headers["Content-Type"] = content_type
        if origin:
            headers["Origin"] = origin
        request = Request(self.base + path, data=data, headers=headers)
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            return response.status, response.read().decode(), response.headers

    def signup(self):
        status, body, _ = self.request("/api/subscribe", b'{"email":"reader@example.com"}', "application/json")
        self.assertEqual(status, 202, body)
        confirmation = self.sent[0][0]["template"]["variables"]
        confirm_url = confirmation["CONFIRM_URL"]
        unsubscribe_url = confirmation["OPT_OUT_URL"]
        return urlsplit(confirm_url), urlsplit(unsubscribe_url)

    def test_daily_reads_cached_report_without_triggering_scans(self):
        status, body, headers = self.request("/api/daily")
        data = json.loads(body)
        self.assertEqual(status, 200)
        self.assertEqual(data["report"]["date"], "2026-11-29")
        self.assertTrue(data["subscriptions_enabled"])
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.scan.assert_not_called()

    def test_confirm_digest_and_explicit_unsubscribe_end_to_end(self):
        confirm, unsubscribe = self.signup()
        self.daily.tick()
        self.assertEqual(len(self.sent), 1)  # Pending subscribers are excluded.
        status, body, _ = self.request(confirm.path + "?" + confirm.query)
        self.assertEqual(status, 200, body)
        self.assertIn("You’re subscribed", body)
        self.daily.tick()
        self.daily.tick()
        self.assertEqual(len(self.sent), 2)
        self.assertIn("A topic", self.sent[1][0]["template"]["variables"]["ROW_1"])
        status, body, _ = self.request(unsubscribe.path + "?" + unsubscribe.query)
        self.assertEqual(status, 200)
        self.assertIn('<form method="post"', body)
        with closing(sqlite3.connect(self.mail.path)) as db:
            self.assertEqual(db.execute("SELECT state FROM subscribers").fetchone()[0], "active")
        token = parse_qs(unsubscribe.query)["token"][0]
        status, body, _ = self.request("/unsubscribe", urlencode(dict(token=token)).encode(), "application/x-www-form-urlencoded")
        self.assertEqual(status, 200)
        self.assertIn("You’re unsubscribed", body)
        self.assertEqual(self.request(confirm.path + "?" + confirm.query)[0], 400)
        self.assertTrue(all(token not in line for line in self.logs))
        self.assertTrue(all(confirm.query not in line for line in self.logs))

    def test_one_click_unsubscribe(self):
        _, unsubscribe = self.signup()
        status, _, _ = self.request(unsubscribe.path + "?" + unsubscribe.query,
                                    b"List-Unsubscribe=One-Click", "application/x-www-form-urlencoded")
        self.assertEqual(status, 200)

    def test_signup_configuration_validation_origin_and_limits(self):
        self.assertEqual(self.request("/api/subscribe", b"bad", "application/json")[0], 400)
        self.assertEqual(self.request("/api/subscribe", b"[]", "application/json")[0], 400)
        self.assertEqual(self.request("/api/subscribe", b"{}", "text/plain")[0], 415)
        self.assertEqual(self.request("/api/subscribe", b"{}", "application/json", "https://unrelated.example")[0], 403)
        self.assertEqual(self.request("/api/subscribe", b"x" * 4097, "application/json")[0], 400)
        self.server.mailing_list.enabled = False
        self.assertEqual(self.request("/api/subscribe", b"{}", "application/json")[0], 503)
        self.assertFalse(json.loads(self.request("/api/daily")[1])["subscriptions_enabled"])
        self.assertEqual(self.sent, [])

    def test_signup_request_throttle(self):
        for _ in range(5):
            self.assertEqual(self.request("/api/subscribe", b"{}", "application/json")[0], 400)
        self.assertEqual(self.request("/api/subscribe", b"{}", "application/json")[0], 429)

    def test_daily_fallback_only_uses_daily_pool_and_eligible_dates(self):
        with patch.object(webapp, "CACHE", self.cache):
            with closing(webapp.database()) as db, db:
                for day, pool in [("2026-11-28", "100"), ("2026-11-29", "20"), ("2026-12-01", "100")]:
                    db.execute("INSERT INTO reports VALUES(?,?,?,?)", (webapp.REPORT_VERSION, day, pool,
                               json.dumps(dict(date=day, by_excess_views=[]))))
            day = self.now.date().replace(day=29)
            self.assertIsNone(webapp.daily_report(day))
            self.assertEqual(webapp.daily_report(day, latest=True)["date"], "2026-11-28")


if __name__ == "__main__":
    unittest.main()
