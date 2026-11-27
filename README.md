# whatstrending

Find English Wikipedia articles getting unusually high traffic on a given day.

## Run locally

Use Python 3.10 or newer. No third-party packages are required.

```powershell
python whatstrending.py --date 2025-01-01 --limit 20 --contact you@example.com
```

Replace the contact value with your email or website so Wikimedia can identify the client. Dates are UTC. Omit the date to use two days ago.

The CLI checks a subset of the day's most-viewed pages, fetches each article's user pageviews, and compares the target date with the median of the previous 28 days. Articles qualify at three times their baseline and at least 1,000 extra views. Results are JSON, sorted by extra views. Pages with incomplete history are skipped.

The candidate list comes from Wikimedia's top-pages feed, so spikes outside that list are invisible to this version. The CLI also skips the main page and titles containing a colon as a simple first-pass filter.

[Wikimedia Analytics API](https://doc.wikimedia.org/generated-data-platform/aqs/analytics-api/reference/page-views.html)

## Planned expansion

1. Validate a Wikimedia bulk pageview source on a historical UTC day. Compare totals for sampled titles against the current all-access, user-only API counts before selecting the source. Use English Wikipedia article namespace metadata so titles containing colons can qualify.
2. Backfill 29 complete days of article counts into a local analytical database, then ingest one new day per run. Track source completeness, handle title changes, and distinguish verified zero views from missing data. Make reruns replace a day atomically.
3. Scan the full target day. The existing 1,000-extra-view rule safely excludes articles below 1,000 target-day views. Retain low-view days in the baseline history. Report coverage and exclusions for incomplete histories.
4. Return every qualifying article with target-day views, baseline, excess views, and growth multiple. Keep excess views as the default ordering and offer an alternate ranking by multiple. Define ties deterministically, report zero-baseline growth separately, and apply output limits after scoring.
5. Verify results against the baseline CLI on overlapping titles, check examples outside the top list, and measure backfill size and daily runtime before scheduling the job.
