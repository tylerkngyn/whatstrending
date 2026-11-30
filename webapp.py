"""Serve the local WikiTrends dashboard."""
import argparse
import json
from datetime import date, datetime, timedelta, timezone
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from functools import lru_cache
import sqlite3
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Condition, Lock
from time import monotonic
from urllib.parse import parse_qs, urlencode, urlsplit

from whatstrending import find_trends, request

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


CONTEXT_FIELDS = {
    "P31": "The topic is classified as {}.",
    "P106": "Their work includes {}.",
    "P136": "The work is associated with {}.",
    "P50": "It was written by {}.",
    "P57": "It was directed by {}.",
    "P27": "They hold citizenship in {}.",
    "P641": "The associated sport is {}.",
    "P17": "The subject is associated with {}.",
    "P495": "The work originates in {}.",
    "P123": "It was published by {}.",
}


def wikidata(**params):
    query = urlencode(dict(action="wbgetentities", format="json", **params))
    with request(f"https://www.wikidata.org/w/api.php?{query}", AGENT) as response:
        return json.load(response).get("entities", {})


@lru_cache(maxsize=128)
def article_summaries(titles):
    if not titles:
        return {}
    entities = wikidata(sites="enwiki", titles="|".join(titles), props="sitelinks|claims", sitefilter="enwiki")
    facts = {}
    for entity in entities.values():
        title = entity.get("sitelinks", {}).get("enwiki", {}).get("title")
        if not title:
            continue
        fields = {}
        for prop in CONTEXT_FIELDS:
            ids = []
            for claim in entity.get("claims", {}).get(prop, []):
                if claim.get("rank") == "deprecated":
                    continue
                value = claim["mainsnak"].get("datavalue", {}).get("value", {})
                if isinstance(value, dict) and value.get("id") and value["id"] not in ids:
                    ids.append(value["id"])
            if ids:
                fields[prop] = ids[:2]
        facts[title.replace(" ", "_")] = fields
    ids = sorted({ident for fields in facts.values() for values in fields.values() for ident in values})
    labels = {}
    for start in range(0, len(ids), 50):
        batch = wikidata(ids="|".join(ids[start:start + 50]), props="labels", languages="en")
        labels.update({ident: entity.get("labels", {}).get("en", {}).get("value")
                       for ident, entity in batch.items()})
    result = {}
    for title, fields in facts.items():
        lines = []
        for prop, ids in fields.items():
            names = [labels[ident] for ident in ids if labels.get(ident)]
            if names:
                if prop == "P31" and fields[prop] == ["Q5"]:
                    continue
                lines.append(CONTEXT_FIELDS[prop].format(" and ".join(names)))
        if "P106" in fields and fields.get("P31") == ["Q5"]:
            occupations = [labels[item] for item in fields["P106"] if labels.get(item)]
            if occupations:
                name = title.replace("_", " ").split(" (", 1)[0]
                article = "an" if occupations[0][0].lower() in "aeiou" else "a"
                lines[0] = f"{name} is {article} {' and '.join(occupations)}."
                if occupations == ["professional wrestler"]:
                    lines = [line for line in lines if line != "The associated sport is professional wrestling."]
        if lines:
            result[title] = " ".join(lines[:4])
    return result


class Dashboard(BaseHTTPRequestHandler):
    def send_body(self, status, kind, body):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path in ("/", "/explore", "/explore/"):
            page = "home.html" if url.path == "/" else "dashboard.html"
            self.send_body(200, "text/html; charset=utf-8", (ROOT / page).read_bytes())
            return
        if url.path in ("/api/yesterday", "/api/yesterday/context"):
            query = parse_qs(url.query)
            try:
                day = date.fromisoformat(query["date"][0]) if "date" in query else date.today() - timedelta(days=1)
                if day > datetime.now(timezone.utc).date():
                    raise ValueError("Date is in the future")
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
    args = parser.parse_args()
    server = ThreadingHTTPServer((args.host, args.port), Dashboard)
    print(f"Dashboard: http://{args.host}:{args.port}", flush=True)
    server.serve_forever()
