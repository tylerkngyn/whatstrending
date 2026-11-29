"""Serve the local What's Trending dashboard."""
import argparse
import json
from datetime import date, datetime, timezone
from functools import lru_cache
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from threading import Lock, local
from time import monotonic
from urllib.parse import parse_qs, urlsplit

from whatstrending import find_trends

ROOT = Path(__file__).resolve().parent
CACHE = Path.home() / ".cache" / "whatstrending"
AGENT = "WhatsTrending/0.3 (https://github.com/tylerkngyn/whatstrending)"
scan_lock = Lock()
request_state = local()


@lru_cache(maxsize=32)
def report(day, limit):
    return find_trends(day, limit, AGENT, CACHE, bulk_history=limit is None,
                       progress=getattr(request_state, "progress", None))


class Dashboard(BaseHTTPRequestHandler):
    def send_body(self, status, kind, body):
        self.send_response(status)
        self.send_header("Content-Type", kind)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        url = urlsplit(self.path)
        if url.path == "/":
            self.send_body(200, "text/html; charset=utf-8", (ROOT / "dashboard.html").read_bytes())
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
        try:
            with scan_lock:
                result = report(day, limit)
        except Exception as error:
            self.log_error("Scan failed: %s", error)
            self.send_body(502, "text/plain", b"Could not load Wikimedia data. Try another date or retry.")
            return
        self.send_body(200, "application/json", json.dumps(result).encode())

    def stream_report(self, day, limit):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

        def emit(event, payload):
            message = f"event: {event}\ndata: {json.dumps(payload)}\n\n"
            self.wfile.write(message.encode())
            self.wfile.flush()

        last_stage, last_time = None, 0
        def progress(stage, count, total, unit):
            nonlocal last_stage, last_time
            now = monotonic()
            if stage != last_stage or count == total or now - last_time >= 0.2:
                emit("progress", dict(stage=stage, count=count, total=total, unit=unit))
                last_stage, last_time = stage, now

        try:
            progress("Waiting for scanner", 0, None, "articles")
            with scan_lock:
                request_state.progress = progress
                result = report(day, limit)
            emit("report", result)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass
        except Exception as error:
            self.log_error("Scan failed: %s", error)
            emit("failed", "Could not load Wikimedia data. Check the date and retry.")
        finally:
            request_state.progress = None


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    server = ThreadingHTTPServer(("127.0.0.1", args.port), Dashboard)
    print(f"Dashboard: http://127.0.0.1:{args.port}", flush=True)
    server.serve_forever()
