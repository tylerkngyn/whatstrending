# WikiTrends

Scan the Wikimedia user-pageview dump for one UTC day and compare the busiest English Wikipedia articles with their previous 28 daily counts. Requires Python 3.10+.

```powershell
python whatstrending.py --date 2025-01-01 --limit 100 --contact you@example.com
```

Set the contact to your email or website. The first run downloads the global daily compressed file, reads it through to the end, and caches an English-only SQLite index under ~/.cache/whatstrending. Use --cache to choose another directory. To import an existing daily user dump, pass --dump with its path and --date with its date.

## Candidate selection and rankings

The scan adds views across access methods for each English Wikipedia title with a recorded page ID. It excludes the main page and recognized non-article namespace prefixes. Ordinary titles containing colons are eligible. Namespace names and aliases come from current English Wikipedia site metadata. Historical titles are compared by name, so a rename can interrupt a baseline.

--limit N selects the N most-viewed eligible titles on the target day, breaking ties by title. The default is 20. There is no 1,000-article cap. Candidates below 1,000 target-day views cannot qualify and need no history lookup.

A trend needs a complete 28-day history, at least three times the median, and at least 1,000 extra views. JSON contains both rankings. by_multiplier orders by views divided by median, then by extra views. by_excess_views orders by views minus median. Title breaks remaining ties. Zero medians have a null multiplier and appear only in the excess ranking.

## Historical data and full coverage

With a numeric limit, the CLI fetches one user-pageview history per candidate from the Analytics API. Use --bulk-history to build and reuse daily SQLite indexes instead. Use --limit all to evaluate every eligible candidate using bulk history. A cold all-article run downloads and processes 29 daily global dumps. Overlapping dates reuse complete indexes. An absent title/day is treated as missing history. The report includes the traffic pool, number of histories checked, and number excluded for incomplete history.

[Wikimedia pageview dumps](https://dumps.wikimedia.org/other/pageview_complete/) · [Analytics API](https://doc.wikimedia.org/generated-data-platform/aqs/analytics-api/reference/page-views.html)

## Web dashboard

Run `python webapp.py` and open http://127.0.0.1:8765 in your browser. Choose a completed UTC date and a positive traffic limit (or `all` for bulk history). Completed reports and article histories are saved in SQLite under ~/.cache/whatstrending. The dashboard opens the newest saved date. Visitors to the same running server share scans and progress, even if the original visitor disconnects. Larger numeric limits reuse histories for the same date. To serve trusted LAN devices, run python webapp.py --host 0.0.0.0 and open the server computer's LAN address on port 8765. Use persistent storage when hosting.

The homepage shows the daily top ten trends as interactive traffic bubbles. Article background comes from Wikipedia’s introductory summaries and links to the source article. These summaries describe the topic as it is documented now, rather than its state on the report date.
