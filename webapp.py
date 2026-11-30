"""Serve the local WikiTrends dashboard."""
import argparse
import json
from collections import OrderedDict, deque
from datetime import date, datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import lru_cache
from html import escape
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Condition, Lock
from time import monotonic
from urllib.parse import parse_qs, quote, urlsplit

from whatstrending import find_trends, request
from daily import DailyReports
from subscriptions import MailingList

ROOT = Path(__file__).resolve().parent
CACHE = Path.home() / ".cache" / "whatstrending"
AGENT = "WikiTrends/0.3 (https://github.com/tylerkngyn/WikiTrends)"
# Increment when rankings, eligibility, or output format changes.
REPORT_VERSION = 1
registry_lock = Lock()
jobs = {}
worker = ThreadPoolExecutor(max_workers=1)


def database():
    CACHE.mkdir(parents=True, exist_ok=True)
    db = sqlite3.connect(CACHE / "reports.sqlite")
    db.execute("CREATE TABLE IF NOT EXISTS reports(version INTEGER, day TEXT, pool TEXT, "
               "body TEXT, PRIMARY KEY(version,day,pool))")
    return db


def daily_report(day, latest=False):
    comparison = "<=" if latest else "="
    with closing(database()) as db:
        row = db.execute(f"SELECT body FROM reports WHERE version=? AND pool='100' AND day {comparison} ? "
                         "ORDER BY day DESC LIMIT 1", (REPORT_VERSION, day.isoformat())).fetchone()
    return json.loads(row[0]) if row else None


class SignupLimiter:
    """Bound confirmation-email requests without retaining an unbounded IP history."""
    def __init__(self):
        self.lock = Lock()
        self.clients = OrderedDict()

    def allow(self, address):
        now = monotonic()
        with self.lock:
            attempts = self.clients.pop(address, deque())
            while attempts and attempts[0] <= now - 600:
                attempts.popleft()
            allowed = len(attempts) < 5
            if allowed:
                attempts.append(now)
            self.clients[address] = attempts
            if len(self.clients) > 4096:
                self.clients.popitem(last=False)
            return allowed


class Scan:
    def __init__(self):
        self.condition = Condition()
        self.sequence = 0
        self.event = ("progress", dict(stage="Waiting for scanner", count=0, total=None, unit="articles"))

    def publish(self, event, payload):
        with self.condition:
            self.event = event, payload
            self.sequence += 1
            self.condition.notify_all()

    def updates(self):
        last = -1
        while True:
            with self.condition:
                self.condition.wait_for(lambda: self.sequence != last)
                last = self.sequence
                event, payload = self.event
            yield event, payload
            if event != "progress":
                return


def build(scan, day, limit, key):
    last_stage, last_time = None, 0
    def progress(stage, count, total, unit):
        nonlocal last_stage, last_time
        now = monotonic()
        if stage != last_stage or count == total or now - last_time >= 0.2:
            scan.publish("progress", dict(stage=stage, count=count, total=total, unit=unit))
            last_stage, last_time = stage, now

    try:
        result = find_trends(day, limit, AGENT, CACHE, bulk_history=limit is None, progress=progress)
        with closing(database()) as db, db:
            db.execute("INSERT OR REPLACE INTO reports VALUES (?,?,?,?)", (*key, json.dumps(result)))
        scan.publish("report", result)
    except Exception as error:
        print(f"Scan failed for {day}: {error}", flush=True)
        scan.publish("failed", "Could not load Wikimedia data. Check the date and retry.")
    finally:
        with registry_lock:
            jobs.pop(key, None)


def get_scan(day, limit):
    key = REPORT_VERSION, day.isoformat(), str(limit or "all")
    with registry_lock:
        if key in jobs:
            return jobs[key]
        scan = Scan()
        with closing(database()) as db:
            row = db.execute("SELECT body FROM reports WHERE version=? AND day=? AND pool=?", key).fetchone()
        if row:
            scan.publish("report", json.loads(row[0]))
        else:
            jobs[key] = scan
            worker.submit(build, scan, day, limit, key)
        return scan


@lru_cache(maxsize=128)
def article_summary(title):
    """Use Wikipedia's lead paragraph rather than inferring prose from entity labels."""
    url = f"https://en.wikipedia.org/api/rest_v1/page/summary/{quote(title, safe='')}"
    with request(url, AGENT) as response:
        page = json.load(response)
    if page.get("type") != "standard":
        return ""
    return page.get("extract", "").strip()


def article_summaries(titles):
    summaries = {}
    for title in titles:
        try:
            summary = article_summary(title)
        except (OSError, ValueError):
            # A missing article or unavailable summary should not hide other topics.
            continue
        if summary:
            summaries[title] = summary
    return summaries


class Dashboard(BaseHTTPRequestHandler):
    def log_request(self, code="-", size="-"):
        # Confirmation/unsubscribe tokens and subscriber addresses stay out of access logs.
        self.log_message('"%s %s %s" %s %s', self.command, urlsplit(self.path).path,
                         self.request_version, str(code), str(size))

    def send_body(self, status, kind, body):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def send_json(self, status, payload):
        self.send_body(status, "application/json; charset=utf-8", json.dumps(payload).encode())

    def subscription_page(self, status, title, message, token=None):
        form = (f'<form method="post" action="/unsubscribe"><input type="hidden" name="token" '
                f'value="{escape(token, quote=True)}"><button>Unsubscribe</button></form>' if token else "")
        page = f'''<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1"><title>{escape(title)} · WikiTrends</title>
<link rel="stylesheet" href="/site.css"><style>
body{{margin:0;background:#fafbf9;color:#202824}}h1{{font:normal 2.5rem/1.15 Georgia,serif;margin-top:40px}}
p{{max-width:65ch;color:#505e55}}button{{font:inherit;padding:8px 14px;background:#264d3c;color:white;
border:0;border-radius:5px;cursor:pointer}}a{{color:inherit;text-underline-offset:5px}}
</style></head><body><main><header class="site-header"><strong><a href="/">WikiTrends</a></strong>
<nav aria-label="Main"><a href="/">Yesterday</a><a href="/explore">Explore</a></nav></header>
<h1>{escape(title)}</h1><p>{escape(message)}</p>{form}<p><a href="/">Return to the daily report</a></p>
</main></body></html>'''
        self.send_body(status, "text/html; charset=utf-8", page.encode())

    def do_POST(self):
        url = urlsplit(self.path)
        if url.path not in ("/api/subscribe", "/unsubscribe"):
            self.send_error(404)
            return
        try:
            size = int(self.headers.get("Content-Length", "0"))
            if not 0 <= size <= 4096:
                raise ValueError
        except ValueError:
            self.send_json(400, dict(message="Request is too large or invalid."))
            return
        body = self.rfile.read(size)
        if url.path == "/unsubscribe":
            try:
                token = (parse_qs(url.query).get("token") or
                         parse_qs(body.decode()).get("token") or [""])[0]
            except UnicodeDecodeError:
                token = ""
            if self.server.mailing_list.unsubscribe(token):
                self.subscription_page(200, "You’re unsubscribed", "You will no longer receive the daily digest.")
            else:
                self.subscription_page(400, "Invalid unsubscribe link", "Please use the unsubscribe link in your email.")
            return
        if not self.server.mailing_list.enabled:
            self.send_json(503, dict(message="Email signup is not available yet."))
            return
        origin = self.headers.get("Origin")
        if origin and (urlsplit(origin).netloc != self.headers.get("Host") or urlsplit(origin).scheme not in ("http", "https")):
            self.send_json(403, dict(message="Please sign up from the WikiTrends website."))
            return
        if self.headers.get_content_type() != "application/json":
            self.send_json(415, dict(message="Send an email address as JSON."))
            return
        if not self.server.signup_limiter.allow(self.client_address[0]):
            self.send_json(429, dict(message="Too many signup attempts. Please try again in ten minutes."))
            return
        try:
            payload = json.loads(body)
            if not isinstance(payload, dict) or not isinstance(payload.get("email"), str):
                raise ValueError("Enter a valid email address.")
            self.server.mailing_list.subscribe(payload["email"])
        except (ValueError, UnicodeDecodeError) as error:
            message = "Enter a valid email address." if isinstance(error, (json.JSONDecodeError, UnicodeDecodeError)) else str(error)
            self.send_json(400, dict(message=message))
            return
        except OSError:
            self.send_json(503, dict(message="We couldn’t send your confirmation email. Please try again shortly."))
            return
        self.send_json(202, dict(message="Check your inbox for a confirmation link. Your daily digest starts after you confirm."))

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path in ("/", "/explore", "/explore/"):
            page = "home.html" if url.path == "/" else "dashboard.html"
            self.send_body(200, "text/html; charset=utf-8", (ROOT / page).read_bytes())
            return
        if url.path == "/site.css":
            self.send_body(200, "text/css; charset=utf-8", (ROOT / "site.css").read_bytes())
            return
        if url.path == "/api/daily":
            self.send_json(200, self.server.daily.status())
            return
        if url.path == "/subscribe/confirm":
            token = parse_qs(url.query).get("token", [""])[0]
            if self.server.mailing_list.confirm(token):
                self.subscription_page(200, "You’re subscribed", "You’ll receive one email when each daily report is ready.")
            else:
                self.subscription_page(400, "Confirmation link expired or invalid", "Return to the homepage and sign up again for a new link.")
            return
        if url.path == "/unsubscribe":
            token = parse_qs(url.query).get("token", [""])[0]
            if self.server.mailing_list.valid_unsubscribe(token):
                self.subscription_page(200, "Unsubscribe from the daily digest", "Choose Unsubscribe to stop receiving these emails.", token)
            else:
                self.subscription_page(400, "Invalid unsubscribe link", "Please use the unsubscribe link in your email.")
            return
        if url.path in ("/api/yesterday", "/api/yesterday/context"):
            query = parse_qs(url.query)
            try:
                day = date.fromisoformat(query["date"][0]) if "date" in query else datetime.now(timezone.utc).date() - timedelta(days=1)
                if day >= datetime.now(timezone.utc).date():
                    raise ValueError("Choose a completed UTC day")
            except ValueError:
                self.send_body(400, "text/plain", b"Choose a valid report date.")
                return
            if url.path.endswith("/context"):
                titles = tuple(query.get("title", [])[:10])
                try:
                    summaries = article_summaries(titles)
                except (OSError, ValueError):
                    summaries = {}
                payload = dict(date=day.isoformat(), summaries=summaries)
                self.send_body(200, "application/json", json.dumps(payload).encode())
            else:
                self.stream_report(day, 100, daily=True)
            return
        if url.path == "/api/latest":
            with closing(database()) as db:
                row = db.execute("SELECT day,pool FROM reports WHERE version=? "
                                 "ORDER BY day DESC, rowid DESC LIMIT 1", (REPORT_VERSION,)).fetchone()
            latest = dict(date=row[0], limit=row[1]) if row else None
            self.send_body(200, "application/json", json.dumps(latest).encode())
            return
        if url.path not in ("/api/report", "/api/stream"):
            self.send_error(404)
            return
        try:
            query = parse_qs(url.query)
            day = date.fromisoformat(query["date"][0])
            if day >= datetime.now(timezone.utc).date():
                raise ValueError("Choose a completed UTC day.")
            value = query["limit"][0]
            limit = None if value == "all" else int(value)
            if limit is not None and not 1 <= limit <= 2**63-1:
                raise ValueError("Choose a positive article limit.")
        except (ValueError, KeyError):
            self.send_body(400, "text/plain", b"Choose a past UTC date and a positive limit or all.")
            return
        if url.path == "/api/stream":
            self.stream_report(day, limit)
            return
        for event, payload in get_scan(day, limit).updates():
            if event == "report":
                self.send_body(200, "application/json", json.dumps(payload).encode())
            elif event == "failed":
                self.send_body(502, "text/plain", payload.encode())

    def stream_report(self, day, limit, daily=False):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

        def emit(event, payload):
            message = f"event: {event}\ndata: {json.dumps(payload)}\n\n"
            self.wfile.write(message.encode())
            self.wfile.flush()

        try:
            if daily:
                emit("date", day.isoformat())
            for event, payload in get_scan(day, limit).updates():
                if daily and event == "report":
                    payload = dict(date=payload["date"], articles=payload["by_excess_views"][:10])
                elif daily and event == "failed":
                    payload = "Yesterday's report is unavailable. The Wikimedia dump may still be publishing."
                emit(event, payload)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    parser.add_argument("--host", default="127.0.0.1", help="Interface to listen on")
    parser.add_argument("--cache", type=Path, default=CACHE, help="Persistent report and subscription storage")
    parser.add_argument("--check-interval", type=int, default=300, help="Seconds between daily report checks")
    args = parser.parse_args()
    if args.check_interval < 1:
        parser.error("--check-interval must be positive")
    CACHE = args.cache
    server = ThreadingHTTPServer((args.host, args.port), Dashboard)
    server.mailing_list = MailingList(CACHE)
    server.signup_limiter = SignupLimiter()
    server.daily = DailyReports(daily_report, get_scan, server.mailing_list, interval=args.check_interval)
    server.daily.start()
    print(f"Dashboard: http://{args.host}:{args.port}", flush=True)
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.daily.stop()
        server.server_close()
