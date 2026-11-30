"""Behavioral checks use an in-memory email service; no messages leave the tests."""
from contextlib import closing
from copy import deepcopy
from datetime import datetime, timezone
import json
from pathlib import Path
import re
import sqlite3
import tempfile
import threading
import unittest
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from subscriptions import CONFIRM_COOLDOWN, CONFIRM_LIFETIME, RETRY_DELAY, SAFE_RETRY_WINDOW, MailingList, RateLimited, normalize_email, digest_variables, PermanentDeliveryError


ENV = {"RESEND_API_KEY": "test-key-never-sent", "WIKITRENDS_FROM_EMAIL": "WikiTrends <digest@example.com>",
       "WIKITRENDS_PUBLIC_URL": "https://trends.example.com"}


class EmailTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.cache = Path(self.directory.name)
        self.now = datetime(2026, 11, 30, 0, 30, tzinfo=timezone.utc).timestamp()
        self.sent = []
        self.fail = False
        self.mail = self.new_list()
        self.report = dict(date="2026-11-29", by_excess_views=[dict(article="Example topic", url="https://en.wikipedia.org/wiki/Example_topic",
                           views=5000, baseline=1000.5, excess_views=3999.5, multiplier=5.0)])

    def transport(self, payload, key):
        self.sent.append((deepcopy(payload), key))
        if self.fail:
            raise OSError("Simulated response loss")
        return "email-" + key

    def new_list(self, **kwargs):
        return MailingList(self.cache, environ=ENV, transport=self.transport, clock=lambda: self.now, **kwargs)

    def token(self, payload, route):
        variable = "CONFIRM_URL" if route == "subscribe/confirm" else "OPT_OUT_URL"
        return parse_qs(urlsplit(payload["template"]["variables"][variable]).query)["token"][0]

    def signup(self, email="reader@example.com"):
        self.mail.subscribe(email)
        confirmation = self.sent[-1][0]
        return self.token(confirmation, "subscribe/confirm"), self.token(confirmation, "unsubscribe")

    def activate(self, email="reader@example.com"):
        token, unsubscribe = self.signup(email)
        self.assertTrue(self.mail.confirm(token))
        return token, unsubscribe

    def test_missing_or_invalid_configuration_disables_delivery(self):
        for env in ({}, {**ENV, "WIKITRENDS_PUBLIC_URL": "http://untrusted.example"},
                    {**ENV, "WIKITRENDS_PUBLIC_URL": "https://user:password@example.com"},
                    {**ENV, "WIKITRENDS_FROM_EMAIL": "bad\r\nX-Header: injection"}):
            mail = MailingList(self.cache, environ=env, transport=self.transport, clock=lambda: self.now)
            self.assertFalse(mail.enabled)
            with self.assertRaises(OSError):
                mail.subscribe("reader@example.com")
            self.assertEqual(mail.retry_pending()["sent"], 0)
        self.assertEqual(self.sent, [])

    def test_email_validation_and_normalization(self):
        self.assertEqual(normalize_email(" Reader+News@Example.COM "), "reader+news@example.com")
        for email in (None, "reader", "Display <reader@example.com>", "x@localhost", "x\n@example.com", ".x@example.com", "a..b@example.com", "x@-bad.example", "x@bad-.example"):
            with self.subTest(email=email), self.assertRaises(ValueError):
                normalize_email(email)

    def test_confirmation_required_and_expires(self):
        token, _ = self.signup()
        self.mail.send_digest(self.report)
        self.assertEqual(len(self.sent), 1, "Unconfirmed subscribers must not receive a digest")
        self.now += CONFIRM_LIFETIME
        self.assertFalse(self.mail.confirm(token))
        self.assertFalse(self.mail.confirm("bad-token"))

    def test_subscribe_throttles_pending_and_active_addresses(self):
        token, _ = self.signup()
        self.mail.subscribe("READER@example.com")
        self.assertEqual(len(self.sent), 1)
        self.now += CONFIRM_COOLDOWN
        new_token, _ = self.signup()
        self.assertEqual(len(self.sent), 2)
        self.assertFalse(self.mail.confirm(token), "Replacement confirmation invalidates the previous link")
        self.assertTrue(self.mail.confirm(new_token))
        self.now += CONFIRM_COOLDOWN
        self.mail.subscribe("reader@example.com")
        self.assertEqual(len(self.sent), 2, "Active subscriptions do not receive another confirmation")

    def test_delivery_is_once_per_subscriber_date_across_restarts(self):
        self.activate()
        self.assertEqual(self.mail.send_digest(self.report)["sent"], 1)
        digest, key = self.sent[-1]
        self.assertIn("+3,999.5 extra", digest["template"]["variables"]["ROW_1"])
        self.assertIn("List-Unsubscribe-Post", digest["headers"])
        self.assertIn("/explore?date=2026-11-29&limit=100", digest["template"]["variables"]["REPORT_URL"])
        self.assertNotIn("html", digest)
        self.assertNotIn("text", digest)
        reloaded = self.new_list()
        self.assertEqual(reloaded.send_digest(self.report)["sent"], 0)
        self.assertEqual(len(self.sent), 2)
        self.now += 24 * 60 * 60
        new_report = {**self.report, "date": "2026-11-30"}
        self.assertEqual(reloaded.send_digest(new_report)["sent"], 1)
        self.assertNotEqual(self.sent[-1][1], key)

    def test_unsubscribe_cancels_pending_delivery_and_prevents_reactivation(self):
        token, unsubscribe = self.activate()
        self.fail = True
        self.assertEqual(self.mail.send_digest(self.report)["failed"], 1)
        self.assertTrue(self.mail.valid_unsubscribe(unsubscribe))
        self.assertTrue(self.mail.unsubscribe(unsubscribe))
        self.assertTrue(self.mail.unsubscribe(unsubscribe), "Unsubscribe is idempotent")
        self.assertFalse(self.mail.confirm(token), "Old confirmation must not undo an opt-out")
        self.fail = False
        self.now += RETRY_DELAY
        self.mail.retry_pending()
        self.mail.send_digest(self.report)
        self.assertEqual(len(self.sent), 2)
        self.assertFalse(self.mail.unsubscribe("invalid"))

    def test_resubscribe_requires_new_confirmation(self):
        old_token, unsubscribe = self.activate()
        self.mail.unsubscribe(unsubscribe)
        self.now += CONFIRM_COOLDOWN
        token, new_unsubscribe = self.signup()
        self.assertNotEqual(unsubscribe, new_unsubscribe)
        self.assertFalse(self.mail.valid_unsubscribe(unsubscribe))
        self.assertFalse(self.mail.confirm(old_token))
        self.mail.send_digest(self.report)
        self.assertEqual(len(self.sent), 2)
        self.assertTrue(self.mail.confirm(token))
        self.assertEqual(self.mail.send_digest(self.report)["sent"], 1)

    def test_failed_confirmation_is_durable_and_retryable(self):
        self.fail = True
        with self.assertRaises(OSError):
            self.mail.subscribe("reader@example.com")
        first = deepcopy(self.sent[0])
        self.fail = False
        self.now += RETRY_DELAY
        reloaded = self.new_list()
        self.assertEqual(reloaded.retry_pending()["sent"], 1)
        self.assertEqual(self.sent[-1], first)
        token = self.token(first[0], "subscribe/confirm")
        self.assertTrue(reloaded.confirm(token))

    def test_retry_uses_identical_frozen_payload_and_idempotency_key(self):
        self.activate()
        self.fail = True
        self.mail.send_digest(self.report)
        first = deepcopy(self.sent[-1])
        self.now += RETRY_DELAY
        self.fail = False
        changed = {**self.report, "by_excess_views": [{**self.report["by_excess_views"][0], "views": 999999}]}
        reloaded = self.new_list()
        reloaded.sender = "New Sender <new@example.com>"
        self.assertEqual(reloaded.send_digest(changed)["sent"], 1)
        self.assertEqual(self.sent[-1], first, "Retries must use byte-equivalent JSON values, not a rebuilt report")

    def test_ambiguous_sends_stop_before_provider_key_expiry(self):
        self.activate()
        self.fail = True
        self.mail.send_digest(self.report)
        self.now += SAFE_RETRY_WINDOW
        self.fail = False
        self.assertEqual(self.mail.retry_pending()["sent"], 0)
        self.assertEqual(len(self.sent), 2)
        with closing(sqlite3.connect(self.mail.path)) as db:
            self.assertEqual(db.execute("SELECT state FROM mail_outbox WHERE kind='digest'").fetchone()[0], "blocked")

    def test_expired_confirmation_and_stale_digest_are_not_retried(self):
        self.fail = True
        with self.assertRaises(OSError):
            self.mail.subscribe("pending@example.com")
        self.now += CONFIRM_LIFETIME
        self.fail = False
        self.assertEqual(self.mail.retry_pending()["sent"], 0)
        self.assertEqual(len(self.sent), 1)
        with self.assertRaises(ValueError):
            self.mail.send_digest(self.report)

    def test_utc_rollover_cancels_a_queued_old_digest(self):
        self.activate()
        self.fail = True
        self.mail.send_digest(self.report)
        self.now += 24 * 60 * 60
        self.fail = False
        self.assertEqual(self.mail.retry_pending()["sent"], 0)
        self.assertEqual(len(self.sent), 2)
        with closing(sqlite3.connect(self.mail.path)) as db:
            self.assertEqual(db.execute("SELECT state FROM mail_outbox WHERE kind='digest'").fetchone()[0], "cancelled")

    def test_provider_rate_limit_keeps_untouched_recipients_queued(self):
        self.activate("first@example.com")
        self.activate("second@example.com")
        calls = []
        def limited(payload, key):
            calls.append(key)
            raise RateLimited(120)
        self.mail.transport = limited
        self.assertEqual(self.mail.send_digest(self.report)["failed"], 1)
        self.assertEqual(len(calls), 1)
        self.mail.retry_pending()
        self.assertEqual(len(calls), 1)
        self.now += RETRY_DELAY
        self.mail.transport = self.transport
        self.assertEqual(self.mail.retry_pending()["sent"], 2)

    def test_resend_sdk_contract_and_retry_after(self):
        import resend
        from resend.exceptions import ResendError
        payload = {"from": ENV["WIKITRENDS_FROM_EMAIL"], "to": ["reader@example.com"],
                   "template": {"id": "wikitrends-confirmation", "variables": {"CONFIRM_URL": "https://example.com", "OPT_OUT_URL": "https://example.com"}}}
        with patch("resend.Emails.send", return_value={"id": "provider-id"}) as send:
            self.assertEqual(self.mail._send_resend(payload, "unique-key"), "provider-id")
        send.assert_called_once_with(payload, {"idempotency_key": "unique-key"})
        self.assertEqual(resend.api_key, ENV["RESEND_API_KEY"])
        error = ResendError(code=429, error_type="rate_limit_exceeded", message="Slow down", suggested_action="Retry", headers={"Retry-After": "90"})
        with patch("resend.Emails.send", side_effect=error), self.assertRaises(RateLimited) as limited:
            self.mail._send_resend(payload, "unique-key")
        self.assertEqual(limited.exception.delay, 90)

    def test_sdk_validation_errors_are_terminal_and_server_errors_retry(self):
        from resend.exceptions import ResendError
        payload = {"from": ENV["WIKITRENDS_FROM_EMAIL"], "to": ["reader@example.com"]}
        for code in (400, 401, 403, 409, 422):
            error = ResendError(code=code, error_type="validation_error", message="Bad request", suggested_action="Fix")
            with self.subTest(code=code), patch("resend.Emails.send", side_effect=error), self.assertRaises(PermanentDeliveryError):
                self.mail._send_resend(payload, "key")
        error = ResendError(code=503, error_type="application_error", message="Unavailable", suggested_action="Retry")
        with patch("resend.Emails.send", side_effect=error), self.assertRaises(OSError) as failed:
            self.mail._send_resend(payload, "key")
        self.assertNotIsInstance(failed.exception, PermanentDeliveryError)

    def test_permanent_error_is_recorded_without_retry(self):
        self.activate()
        def rejected(payload, key):
            raise PermanentDeliveryError("Request rejected")
        self.mail.transport = rejected
        self.assertEqual(self.mail.send_digest(self.report)["failed"], 1)
        self.now += RETRY_DELAY
        self.mail.transport = self.transport
        self.assertEqual(self.mail.retry_pending()["sent"], 0)
        with closing(sqlite3.connect(self.mail.path)) as db:
            self.assertEqual(db.execute("SELECT state FROM mail_outbox WHERE kind='digest'").fetchone()[0], "failed")

    def test_transient_errors_use_bounded_exponential_backoff(self):
        self.activate()
        self.fail = True
        self.mail.send_digest(self.report)
        for expected in (RETRY_DELAY, RETRY_DELAY * 2, RETRY_DELAY * 4):
            with closing(sqlite3.connect(self.mail.path)) as db:
                retry_at = db.execute("SELECT retry_at FROM mail_outbox WHERE kind='digest'").fetchone()[0]
            self.assertEqual(retry_at - self.now, expected)
            self.now = retry_at
            self.mail.retry_pending()

    def test_sandbox_sender_requires_explicit_test_mode(self):
        env = {**ENV, "WIKITRENDS_FROM_EMAIL": "WikiTrends <onboarding@resend.dev>"}
        self.assertFalse(MailingList(self.cache, environ=env, transport=self.transport).enabled)
        env["WIKITRENDS_EMAIL_MODE"] = "test"
        mail = MailingList(self.cache, environ=env, transport=self.transport, clock=lambda: self.now)
        self.assertTrue(mail.enabled)
        self.assertTrue(mail.test_mode)
        with self.assertRaises(ValueError):
            mail.subscribe("person@example.com")
        mail.subscribe("delivered+signup@resend.dev")
        self.assertEqual(self.sent[-1][0]["to"], ["delivered+signup@resend.dev"])
        env["WIKITRENDS_FROM_EMAIL"] = ENV["WIKITRENDS_FROM_EMAIL"]
        self.assertFalse(MailingList(self.cache, environ=env, transport=self.transport).enabled)

    def test_test_mode_does_not_send_old_queued_real_recipients(self):
        self.activate()
        self.fail = True
        self.mail.send_digest(self.report)
        self.fail = False
        self.now += RETRY_DELAY
        env = {**ENV, "WIKITRENDS_EMAIL_MODE": "test", "WIKITRENDS_FROM_EMAIL": "WikiTrends <onboarding@resend.dev>"}
        sandbox = MailingList(self.cache, environ=env, transport=self.transport, clock=lambda: self.now)
        self.assertEqual(sandbox.retry_pending()["sent"], 0)
        self.assertEqual(len(self.sent), 2)

    def test_concurrent_workers_claim_one_delivery(self):
        self.activate()
        self.fail = True
        self.mail.send_digest(self.report)
        self.fail = False
        self.now += RETRY_DELAY
        claimed = threading.Event()
        release = threading.Event()
        calls = []
        def slow_transport(payload, key):
            calls.append(key)
            claimed.set()
            self.assertTrue(release.wait(5))
            return "accepted"
        first = MailingList(self.cache, environ=ENV, transport=slow_transport, clock=lambda: self.now)
        second = self.new_list()
        thread = threading.Thread(target=first.retry_pending)
        thread.start()
        self.assertTrue(claimed.wait(5))
        self.assertEqual(second.retry_pending()["sent"], 0)
        release.set()
        thread.join(5)
        self.assertFalse(thread.is_alive())
        self.assertEqual(len(calls), 1)

    def test_rendering_escapes_titles_and_preserves_source_links(self):
        report = {**self.report, "by_excess_views": [{**self.report["by_excess_views"][0], "article": '<script>alert("x")</script>', "url": "javascript:alert(1)"}]}
        variables = digest_variables(report, ENV["WIKITRENDS_PUBLIC_URL"], "https://trends.example.com/unsubscribe?token=token")
        html = variables["ROW_1"]
        self.assertNotIn("<script>", html)
        self.assertNotIn("javascript:", html)
        self.assertIn("&lt;script&gt;", html)
        self.assertIn("https://en.wikipedia.org/wiki/", html)
        self.assertEqual(variables["ROW_10"], "")
        self.assertTrue(all(len(value) <= 2000 for value in variables.values()))
        empty = {**self.report, "by_excess_views": []}
        self.assertIn("No articles met", digest_variables(empty, ENV["WIKITRENDS_PUBLIC_URL"], "https://trends.example.com/unsubscribe?token=token")["ROW_1"])


if __name__ == "__main__":
    unittest.main()
