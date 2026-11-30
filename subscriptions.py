"""Confirmed subscriptions and durable, templated delivery through the Resend SDK."""
from contextlib import closing
from datetime import datetime, timedelta, timezone
from email.utils import parseaddr, parsedate_to_datetime
from hashlib import sha256
from html import escape
import json
import math
import os
from pathlib import Path
import re
import secrets
import sqlite3
from threading import Lock
from time import monotonic, sleep, time
from urllib.parse import quote, urlencode, urlsplit

CONFIRM_LIFETIME = 24 * 60 * 60
CONFIRM_COOLDOWN = 10 * 60
RETRY_DELAY = 5 * 60
# Resend retains keys for 24 hours. Stop earlier if a response was lost.
SAFE_RETRY_WINDOW = 23 * 60 * 60
SEND_LEASE = 2 * 60
SDK_LOCK = Lock()


class PermanentDeliveryError(OSError):
    """The request must be fixed before another send can succeed."""


class RateLimited(OSError):
    def __init__(self, delay):
        super().__init__("Email service is temporarily rate limited.")
        self.delay = max(1, delay) if math.isfinite(delay) else RETRY_DELAY


def normalize_email(value):
    """Accept a single mailbox, without display names or header characters."""
    if not isinstance(value, str) or len(value) > 254:
        raise ValueError("Enter a valid email address.")
    value = value.strip()
    if value.count("@") != 1:
        raise ValueError("Enter a valid email address.")
    local, domain = value.rsplit("@", 1)
    try:
        domain = domain.encode("idna").decode("ascii").lower()
    except UnicodeError:
        raise ValueError("Enter a valid email address.") from None
    if (not re.fullmatch(r"[A-Za-z0-9.!#$%&'*+/=?^_`{|}~-]{1,64}", local)
            or local.startswith(".") or local.endswith(".") or ".." in local
            or not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?)+", domain)
            or len(local) + len(domain) + 1 > 254):
        raise ValueError("Enter a valid email address.")
    return f"{local.lower()}@{domain}"


def token_hash(token):
    return sha256(token.encode()).hexdigest()


def number(value):
    if not isinstance(value, (int, float)) or not math.isfinite(value):
        return "—"
    return f"{value:,.1f}".rstrip("0").rstrip(".")


def article_url(article):
    url = article.get("url", "")
    parts = urlsplit(url)
    if parts.scheme == "https" and parts.netloc == "en.wikipedia.org":
        return url
    return "https://en.wikipedia.org/wiki/" + quote(article["article"].replace(" ", "_"), safe="")


def digest_variables(report, public_url, unsubscribe_url):
    """Render only the variable article rows; the email layout lives in Resend."""
    variables = dict(REPORT_DATE=report["date"],
                     REPORT_URL=public_url + "/explore?" + urlencode(dict(date=report["date"], limit=100)),
                     OPT_OUT_URL=unsubscribe_url,
                     **{f"ROW_{index}": "" for index in range(1, 11)})
    for rank, article in enumerate(report["by_excess_views"][:10], 1):
        name = article["article"]
        if len(name) > 150:
            name = name[:147] + "…"
        url = article_url(article)
        multiplier = number(article.get("multiplier")) + "×" if article.get("multiplier") is not None else "Zero median"
        views, baseline, excess = (number(article[key]) for key in ("views", "baseline", "excess_views"))
        variables[f"ROW_{rank}"] = (
            f'<tr><td style="padding:14px 0;border-top:1px solid #dce1dd">'
            f'<strong>{rank}. <a href="{escape(url, quote=True)}" style="color:#264d3c">{escape(name)}</a></strong>'
            f'<br><span style="color:#505e55">{views} views · {baseline} median · +{excess} extra · {multiplier}</span></td></tr>')
    if not report["by_excess_views"]:
        variables["ROW_1"] = '<tr><td style="padding:14px 0">No articles met the trend thresholds for this date.</td></tr>'
    if any(len(value) > 2000 for value in variables.values()):
        raise ValueError("A report field exceeds the email template limit.")
    return variables


class MailingList:
    def __init__(self, cache, environ=None, transport=None, clock=None):
        env = os.environ if environ is None else environ
        self.public_url = env.get("WIKITRENDS_PUBLIC_URL", "").strip().rstrip("/")
        self.sender = env.get("WIKITRENDS_FROM_EMAIL", "").strip()
        self.api_key = env.get("RESEND_API_KEY", "").strip()
        self.mode = env.get("WIKITRENDS_EMAIL_MODE", "production").strip().lower()
        self.test_mode = self.mode == "test"
        self.confirmation_template = env.get("RESEND_CONFIRMATION_TEMPLATE", "wikitrends-confirmation").strip()
        self.digest_template = env.get("RESEND_DIGEST_TEMPLATE", "wikitrends-daily-digest").strip()
        self.clock = time if clock is None else clock
        self.transport = self._send_resend if transport is None else transport
        self._pause_until = 0
        self._transport_lock = Lock()
        self._last_send = 0
        self.enabled = self._configured()
        self.path = Path(cache) / "subscriptions.sqlite"
        self.path.parent.mkdir(parents=True, exist_ok=True)
        try:
            descriptor = os.open(self.path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            os.close(descriptor)
        except FileExistsError:
            pass
        self.path.chmod(0o600)
        with closing(self._database()) as db, db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS subscribers(
                    id INTEGER PRIMARY KEY, email TEXT NOT NULL UNIQUE,
                    state TEXT NOT NULL, created REAL NOT NULL,
                    confirm_hash TEXT UNIQUE, confirm_expires REAL,
                    confirmation_at REAL, unsubscribe_hash TEXT NOT NULL UNIQUE,
                    unsubscribe_token TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS mail_outbox(
                    key TEXT PRIMARY KEY, subscriber_id INTEGER NOT NULL,
                    kind TEXT NOT NULL, report_day TEXT, token_hash TEXT,
                    body TEXT NOT NULL, state TEXT NOT NULL DEFAULT 'pending',
                    created REAL NOT NULL, first_attempt REAL,
                    retry_at REAL NOT NULL DEFAULT 0, lease_until REAL NOT NULL DEFAULT 0,
                    attempts INTEGER NOT NULL DEFAULT 0, provider_id TEXT,
                    UNIQUE(subscriber_id, kind, report_day),
                    FOREIGN KEY(subscriber_id) REFERENCES subscribers(id));
            """)

    def _configured(self):
        if not all((self.public_url, self.sender, self.api_key)):
            return False
        try:
            parsed = urlsplit(self.public_url)
            valid_scheme = parsed.scheme == "https" or (parsed.scheme == "http" and parsed.hostname in ("localhost", "127.0.0.1", "::1"))
            valid_url = valid_scheme and parsed.hostname and not parsed.username and not parsed.password and not parsed.query and not parsed.fragment and parsed.path in ("", "/")
            sender = normalize_email(parseaddr(self.sender)[1])
            if self.mode not in ("test", "production"):
                return False
            if self.test_mode != (sender == "onboarding@resend.dev"):
                return False
            if not self.confirmation_template or not self.digest_template:
                return False
            return bool(valid_url and "\n" not in self.sender and "\r" not in self.sender and "\n" not in self.api_key and "\r" not in self.api_key)
        except ValueError:
            return False

    def _database(self):
        db = sqlite3.connect(self.path, timeout=30)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA foreign_keys=ON")
        return db

    def _unsubscribe_url(self, token):
        return self.public_url + "/unsubscribe?" + urlencode(dict(token=token))

    def _recipient_allowed(self, email):
        return not self.test_mode or re.fullmatch(r"delivered(?:\+[a-z0-9._-]+)?@resend\.dev", email) is not None

    def _payload(self, email, template, variables, unsubscribe_url):
        return {"from": self.sender, "to": [email],
                "template": {"id": template, "variables": variables},
                "headers": {"List-Unsubscribe": f"<{unsubscribe_url}>", "List-Unsubscribe-Post": "List-Unsubscribe=One-Click"}}

    def subscribe(self, email):
        email = normalize_email(email)
        if not self._recipient_allowed(email):
            raise ValueError("Testing is limited to delivered@resend.dev or a delivered+label@resend.dev address.")
        if not self.enabled:
            raise OSError("Email subscriptions are not available yet.")
        now = self.clock()
        with closing(self._database()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            existing = db.execute("SELECT * FROM subscribers WHERE email=?", (email,)).fetchone()
            if existing and (existing["state"] == "active" or (existing["confirmation_at"] is not None and now - existing["confirmation_at"] < CONFIRM_COOLDOWN)):
                return
            token, unsubscribe = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
            if existing:
                subscriber_id = existing["id"]
                db.execute("UPDATE subscribers SET state='pending', confirm_hash=?, confirm_expires=?, confirmation_at=?, unsubscribe_hash=?, unsubscribe_token=? WHERE id=?",
                           (token_hash(token), now + CONFIRM_LIFETIME, now, token_hash(unsubscribe), unsubscribe, subscriber_id))
                db.execute("UPDATE mail_outbox SET state='cancelled' WHERE subscriber_id=? AND kind='confirmation' AND state!='sent'", (subscriber_id,))
            else:
                cursor = db.execute("INSERT INTO subscribers(email,state,created,confirm_hash,confirm_expires,confirmation_at,unsubscribe_hash,unsubscribe_token) VALUES (?,'pending',?,?,?,?,?,?)",
                                    (email, now, token_hash(token), now + CONFIRM_LIFETIME, now, token_hash(unsubscribe), unsubscribe))
                subscriber_id = cursor.lastrowid
            confirm_url = self.public_url + "/subscribe/confirm?" + urlencode(dict(token=token))
            unsubscribe_url = self._unsubscribe_url(unsubscribe)
            payload = self._payload(email, self.confirmation_template,
                                    dict(CONFIRM_URL=confirm_url, OPT_OUT_URL=unsubscribe_url), unsubscribe_url)
            key = "confirmation-" + secrets.token_hex(16)
            db.execute("INSERT INTO mail_outbox(key,subscriber_id,kind,token_hash,body,created) VALUES (?,?,'confirmation',?,?,?)",
                       (key, subscriber_id, token_hash(token), json.dumps(payload), now))
        if self._deliver(key) == "failed":
            raise OSError("Could not send the confirmation email. Please try again later.")

    def confirm(self, token):
        if not isinstance(token, str) or not token or len(token) > 200:
            return False
        with closing(self._database()) as db, db:
            row = db.execute("SELECT id,state,confirm_expires FROM subscribers WHERE confirm_hash=?", (token_hash(token),)).fetchone()
            if not row or row["state"] not in ("pending", "active") or row["confirm_expires"] <= self.clock():
                return False
            db.execute("UPDATE subscribers SET state='active' WHERE id=?", (row["id"],))
        return True

    def valid_unsubscribe(self, token):
        if not isinstance(token, str) or not token or len(token) > 200:
            return False
        with closing(self._database()) as db:
            return db.execute("SELECT 1 FROM subscribers WHERE unsubscribe_hash=?", (token_hash(token),)).fetchone() is not None

    def unsubscribe(self, token):
        if not isinstance(token, str) or not token or len(token) > 200:
            return False
        with closing(self._database()) as db, db:
            row = db.execute("SELECT id FROM subscribers WHERE unsubscribe_hash=?", (token_hash(token),)).fetchone()
            if not row:
                return False
            db.execute("UPDATE subscribers SET state='unsubscribed',confirm_hash=NULL,confirm_expires=NULL WHERE id=?", (row["id"],))
            db.execute("UPDATE mail_outbox SET state='cancelled' WHERE subscriber_id=? AND state!='sent'", (row["id"],))
        return True

    def _yesterday(self):
        return (datetime.fromtimestamp(self.clock(), timezone.utc).date() - timedelta(days=1)).isoformat()

    def send_digest(self, report):
        if report["date"] != self._yesterday():
            raise ValueError("Only the report for yesterday UTC can be emailed.")
        if not self.enabled:
            return dict(sent=0, failed=0, skipped=0)
        with closing(self._database()) as db, db:
            for subscriber in db.execute("SELECT * FROM subscribers WHERE state='active'").fetchall():
                unsubscribe_url = self._unsubscribe_url(subscriber["unsubscribe_token"])
                if not self._recipient_allowed(subscriber["email"]):
                    continue
                variables = digest_variables(report, self.public_url, unsubscribe_url)
                payload = self._payload(subscriber["email"], self.digest_template, variables, unsubscribe_url)
                db.execute("INSERT OR IGNORE INTO mail_outbox(key,subscriber_id,kind,report_day,body,created) VALUES (?,?,'digest',?,?,?)",
                           ("digest-" + secrets.token_hex(16), subscriber["id"], report["date"], json.dumps(payload), self.clock()))
        return self.retry_pending()

    def _claim(self, key):
        now = self.clock()
        if now < self._pause_until:
            return None
        with closing(self._database()) as db, db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT o.*,s.state AS subscription_state,s.confirm_expires,s.confirm_hash FROM mail_outbox o JOIN subscribers s ON s.id=o.subscriber_id WHERE o.key=?", (key,)).fetchone()
            if not row or row["state"] not in ("pending", "sending") or row["retry_at"] > now or row["lease_until"] > now:
                return None
            eligible = ((row["kind"] == "confirmation" and row["subscription_state"] == "pending"
                         and row["confirm_hash"] == row["token_hash"] and row["confirm_expires"] > now)
                        or (row["kind"] == "digest" and row["subscription_state"] == "active" and row["report_day"] == self._yesterday()))
            if not eligible:
                db.execute("UPDATE mail_outbox SET state='cancelled' WHERE key=?", (key,))
                return None
            if row["first_attempt"] is not None and now - row["first_attempt"] >= SAFE_RETRY_WINDOW:
                db.execute("UPDATE mail_outbox SET state='blocked' WHERE key=?", (key,))
                return None
            db.execute("UPDATE mail_outbox SET state='sending',first_attempt=coalesce(first_attempt,?),lease_until=?,attempts=attempts+1 WHERE key=?",
                       (now, now + SEND_LEASE, key))
            return json.loads(row["body"])

    def _deliver(self, key):
        payload = self._claim(key)
        if payload is None:
            return "skipped"
        try:
            recipients = payload.get("to", [])
            if (not isinstance(recipients, list) or not recipients
                    or any(not self._recipient_allowed(email) for email in recipients)):
                raise PermanentDeliveryError("This recipient is not allowed in email test mode.")
            provider_id = self.transport(payload, key)
            if not isinstance(provider_id, str) or not provider_id:
                raise OSError("Email service did not acknowledge delivery.")
        except PermanentDeliveryError:
            with closing(self._database()) as db, db:
                db.execute("UPDATE mail_outbox SET state='failed',lease_until=0 WHERE key=? AND state='sending'", (key,))
            return "failed"
        except (OSError, ValueError) as error:
            with closing(self._database()) as db:
                attempts = db.execute("SELECT attempts FROM mail_outbox WHERE key=?", (key,)).fetchone()[0]
            backoff = min(3600, RETRY_DELAY * 2 ** min(max(0, attempts - 1), 4))
            delay = max(error.delay, backoff) if isinstance(error, RateLimited) else backoff
            if isinstance(error, RateLimited):
                self._pause_until = self.clock() + delay
            with closing(self._database()) as db, db:
                db.execute("UPDATE mail_outbox SET state='pending',retry_at=?,lease_until=0 WHERE key=? AND state='sending'", (self.clock() + delay, key))
            return "failed"
        with closing(self._database()) as db, db:
            db.execute("UPDATE mail_outbox SET state='sent',provider_id=?,lease_until=0 WHERE key=? AND state='sending'", (provider_id, key))
        return "sent"

    def retry_pending(self, limit=50):
        counts = dict(sent=0, failed=0, skipped=0)
        if not self.enabled:
            return counts
        with closing(self._database()) as db:
            keys = [row[0] for row in db.execute("SELECT key FROM mail_outbox WHERE state IN ('pending','sending') AND retry_at<=? AND lease_until<=? ORDER BY created LIMIT ?", (self.clock(), self.clock(), limit))]
        for key in keys:
            counts[self._deliver(key)] += 1
            if self.clock() < self._pause_until:
                break
        return counts

    def _send_resend(self, payload, key):
        # SDK import is lazy so report-only use works before email dependencies are installed.
        try:
            import resend
            from resend.exceptions import ResendError
        except ImportError:
            raise PermanentDeliveryError("Install requirements.txt before enabling email.") from None
        with self._transport_lock:
            sleep(max(0, 0.15 - (monotonic() - self._last_send)))
            self._last_send = monotonic()
        try:
            # The SDK uses a module-level key; serialize key selection and sending.
            with SDK_LOCK:
                resend.api_key = self.api_key
                response = resend.Emails.send(payload, {"idempotency_key": key})
            return response.get("id")
        except ResendError as error:
            try:
                code = int(error.code)
            except (ValueError, TypeError):
                code = 500
            if code == 429:
                headers = {name.lower(): value for name, value in error.headers.items()}
                retry_after = headers.get("retry-after", "")
                try:
                    delay = float(retry_after)
                except (ValueError, TypeError):
                    try:
                        delay = parsedate_to_datetime(retry_after).timestamp() - self.clock()
                    except (TypeError, ValueError, OverflowError):
                        delay = RETRY_DELAY
                raise RateLimited(delay) from None
            if 400 <= code < 500 and error.error_type != "concurrent_idempotent_requests":
                raise PermanentDeliveryError(f"Email request was rejected (HTTP {code}).") from None
            raise OSError("Email service is temporarily unavailable.") from None
        except ValueError:
            raise PermanentDeliveryError("Email request contains invalid parameters.") from None
