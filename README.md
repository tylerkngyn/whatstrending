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

Install the web app dependencies with `python3 -m venv .venv` and `.venv/bin/python -m pip install -r requirements.txt`. Run `.venv/bin/python webapp.py` and open http://127.0.0.1:8765 in your browser. Choose a completed UTC date and a positive traffic limit (or `all` for bulk history). Completed reports and article histories are saved in SQLite under ~/.cache/whatstrending. The dashboard opens the newest saved date. Visitors to the same running server share scans and progress, even if the original visitor disconnects. Larger numeric limits reuse histories for the same date. To serve trusted LAN devices, run python webapp.py --host 0.0.0.0 and open the server computer's LAN address on port 8765. Use persistent storage when hosting.

The homepage shows the daily top ten trends as interactive traffic bubbles. Article background comes from Wikipedia’s introductory summaries and links to the source article. These summaries describe the topic as it is documented now, rather than its state on the report date.

## Automatic daily reports

`.venv/bin/python webapp.py` starts a background worker immediately, even with no browser open. Every five minutes it checks for the previous **UTC** day's report using the top 100 eligible articles. Missing or failed Wikimedia data is retried after 15 minutes. Completed reports are reused after restarts. The homepage shows the newest completed daily report while a newer one processes, labels its actual date, and checks for updates once a minute and when you return to the tab.

Keep one server process running on an always-on host for unattended daily updates. A sleeping or powered-off laptop cannot generate reports or send email; on restart, the worker catches up to yesterday rather than emailing a backlog of old reports. Use `--cache /path/to/persistent-storage` for report indexes, histories, subscriptions, and delivery records. Daily indexes consume disk space as new dates accumulate. `--check-interval 300` controls the worker's polling interval in seconds.

## Email subscriptions with Resend

The homepage includes a daily digest signup form. Email remains disabled until the required environment variables are configured. Messages use the official Resend Python SDK and published templates managed in Resend. Create a Resend account, verify your sender domain, and set your public website URL so confirmation, unsubscribe, and historical report links work for recipients.

Copy `.env.example` to `.env`, replace its placeholders, then export the variables before starting the server. The application reads the process environment; it does not load `.env` automatically. For macOS/Linux shells:

```sh
set -a
. ./.env
set +a
.venv/bin/python webapp.py
```

- `RESEND_API_KEY`: your sending API key.
- `WIKITRENDS_FROM_EMAIL`: a verified sender, such as `WikiTrends <digest@example.com>`.
- `WIKITRENDS_PUBLIC_URL`: your public HTTPS origin, such as `https://trends.example.com`, without a path. HTTP localhost URLs are accepted for local development only.
- `WIKITRENDS_EMAIL_MODE`: `production` (default) or `test`. Test mode uses `WikiTrends <onboarding@resend.dev>` and permits only Resend’s synthetic `delivered@resend.dev` recipients, including labels such as `delivered+signup@resend.dev`. Production rejects the test sender.
- `RESEND_CONFIRMATION_TEMPLATE`: published confirmation template ID/alias (default `wikitrends-confirmation`). Required variables: `CONFIRM_URL`, `OPT_OUT_URL`.
- `RESEND_DIGEST_TEMPLATE`: published digest template ID/alias (default `wikitrends-daily-digest`). Required variables: `REPORT_DATE`, `REPORT_URL`, `OPT_OUT_URL`, and `ROW_1` through `ROW_10`.

The templates contain the static email layout in Resend. The app supplies escaped article rows and per-recipient links. Keep variable names exact and publish template changes before sending. Each variable must stay within Resend’s 2,000-character limit.

### Local testing setup

The local `.env` is configured for synthetic recipients with a sending-only key named **WikiTrends local testing**. It is ignored by Git and has owner-only permissions. The account’s setup access is kept in the OS credential store, separate from the app key. The published template aliases above are already configured in Resend. To test signup, use `delivered@resend.dev`; no real inbox receives those synthetic test messages. Open the sent confirmation email in the Resend dashboard to follow its confirmation link. A verified sender domain and public backend will be needed before switching to production.

GitHub Pages can serve the static frontend, but it cannot run this Python HTTP server, subscription API, or background worker. Deploy those on a separate backend before pointing a public Pages frontend at them. Keep the API key exclusively on the backend. A `github.io` site address does not provide the DNS control needed to verify a Resend sender domain.

[Resend sending API](https://resend.com/docs/api-reference/emails/send-email) · [Provider idempotency behavior](https://resend.com/docs/dashboard/emails/idempotency-keys)

Signing up sends a confirmation link that expires after 24 hours. Only confirmed subscribers receive the top ten trends, including daily views, 28-day medians, extra views, and links to the original articles and dated Explore report. Each digest includes an unsubscribe link and one-click unsubscribe headers. Opening the unsubscribe page alone does not cancel the subscription; submitting its form or a mail client's one-click request does. Signup requests are limited per address and per client IP. If you deploy behind a reverse proxy, all requests may share the proxy's IP for this limit.

SQLite stores subscribers and an email outbox under the configured cache directory. Successful provider acceptance is recorded once per subscriber/report date. Network, rate-limit, and server failures retry with the same stored message and provider idempotency key; non-retryable validation or authentication failures are marked failed for review. Ambiguous attempts stop after 23 hours, before the provider's 24-hour key window expires; those outbox rows remain `blocked` for manual review rather than risking a duplicate. Historical or missed-day digests are not automatically backfilled. Retain this database across restarts and deployments.

No mail is sent during tests. Run the regression checks with:

```sh
.venv/bin/python -m unittest discover -v
```
