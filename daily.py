"""Prepare each UTC day's report independently of homepage visitors."""
from datetime import datetime, timedelta, timezone
from threading import Event, Lock, Thread


class DailyReports:
    def __init__(self, lookup, start_scan, mailing_list, *, now=None, interval=300, retry=900):
        self.lookup = lookup
        self.start_scan = start_scan
        self.mailing_list = mailing_list
        self.now = now or (lambda: datetime.now(timezone.utc))
        self.interval = interval
        self.retry = retry
        self.lock = Lock()
        self.stopped = Event()
        self.thread = None
        self.day = None
        self.scan = None
        self.retry_at = 0

    def target(self):
        return self.now().astimezone(timezone.utc).date() - timedelta(days=1)

    def tick(self):
        """One scheduler pass; all downloads use the server's existing shared scanner."""
        target = self.target()
        report = self.lookup(target)
        with self.lock:
            if self.day != target:
                self.day, self.scan, self.retry_at = target, None, 0
            if report:
                self.scan, self.retry_at = None, 0
            else:
                if self.scan:
                    with self.scan.condition:
                        event, payload = self.scan.event
                    if event == "failed":
                        self.scan = None
                        self.retry_at = self.now().timestamp() + self.retry
                    elif event == "report":
                        report = payload
                        self.scan, self.retry_at = None, 0
                if not report and self.scan is None and self.now().timestamp() >= self.retry_at:
                    self.scan = self.start_scan(target, 100)
        if report:
            # The mailing list persists recipients and deliveries, including retries.
            self.mailing_list.send_digest(report)
        else:
            self.mailing_list.retry_pending()

    def status(self):
        target = self.target()
        report = self.lookup(target, latest=True)
        updating = report is None or report["date"] != target.isoformat()
        progress = None
        with self.lock:
            delayed = self.day == target and self.retry_at > self.now().timestamp()
            if updating and self.day == target and self.scan:
                with self.scan.condition:
                    event, payload = self.scan.event
                if event == "progress":
                    progress = payload.copy()
                elif event == "failed":
                    delayed = True
        message = ""
        if updating:
            message = ("Yesterday’s report is not ready yet. We’ll retry automatically."
                       if delayed else "Preparing yesterday’s report.")
            if report:
                message += f" Showing the latest completed report from {report['date']}."
        return dict(target_date=target.isoformat(),
                    report=dict(date=report["date"], articles=report["by_excess_views"][:10]) if report else None,
                    updating=updating, progress=progress, message=message,
                    subscriptions_enabled=self.mailing_list.enabled,
                    subscriptions_test_mode=bool(getattr(self.mailing_list, "test_mode", False)))

    def start(self):
        if self.thread is not None:
            return
        self.thread = Thread(target=self.run, name="daily-reports", daemon=True)
        self.thread.start()

    def run(self):
        while not self.stopped.is_set():
            try:
                self.tick()
            except Exception as error:
                print(f"Daily update failed: {error}", flush=True)
            self.stopped.wait(self.interval)

    def stop(self):
        self.stopped.set()
        if self.thread:
            self.thread.join(timeout=2)
