"""Rank daily Wikipedia traffic spikes against a 28-day baseline."""

import argparse
import json
from datetime import date, datetime, timedelta, timezone
from statistics import median
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen

BASE_URL = "https://wikimedia.org/api/rest_v1/metrics/pageviews"
PROJECT = "en.wikipedia.org"
#measure the median view count over this many baseline days before the date we check
#if selected day has at least 3x the median and 1000 more views, it qualifies
BASELINE_DAYS = 28

#make one API request
def fetch(path, user_agent):
    request = Request(
        f"{BASE_URL}/{path}",
        headers={"User-Agent": user_agent, "Accept": "application/json"},
    )
    with urlopen(request, timeout=15) as response:
        return json.load(response)

#finds and ranks the articles
#target = date
#limit = # of articles
#return in order of extra views above the median
def find_trends(target, limit, user_agent):
    top = fetch(f"top/{PROJECT}/all-access/{target:%Y/%m/%d}", user_agent)
    candidates = [
        entry["article"]
        for entry in top["items"][0]["articles"]
        if entry["article"] != "Main_Page" and ":" not in entry["article"]
    ]
    start = target - timedelta(days=BASELINE_DAYS)
    trends = []
    for article in candidates[:limit]:
        path = (
            f"per-article/{PROJECT}/all-access/user/{quote(article, safe='')}"
            f"/daily/{start:%Y%m%d}/{target:%Y%m%d}"
        )
        try:
            history = fetch(path, user_agent)
        except HTTPError as error:
            if error.code == 404:
                continue
            raise

        counts = {item["timestamp"][:8]: item["views"] for item in history["items"]}
        baseline_counts = [
            counts.get(f"{start + timedelta(days=offset):%Y%m%d}")
            for offset in range(BASELINE_DAYS)
        ]
        views = counts.get(f"{target:%Y%m%d}")
        if views is None or None in baseline_counts:
            continue

        baseline = median(baseline_counts)
        excess = views - baseline
        if views >= 3 * baseline and excess >= 1000:
            trends.append(
                {
                    "article": article.replace("_", " "),
                    "views": views,
                    "baseline": baseline,
                    "excess_views": excess,
                    "url": f"https://{PROJECT}/wiki/{quote(article, safe='')}",
                }
            )
    return sorted(trends, key=lambda trend: trend["excess_views"], reverse=True)

#run the CLI (command line interface)
#will check the first limit articles
#return the articles OUT OF THAT LIMIT that qualify
def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--date",
        type=date.fromisoformat,
        default=datetime.now(timezone.utc).date() - timedelta(days=2),
        help="UTC date in YYYY-MM-DD format (default: two days ago)",
    )
    parser.add_argument("--limit", type=int, default=20, help="Articles to check")
    parser.add_argument("--contact", required=True, help="Email or URL for Wikimedia")
    args = parser.parse_args()
    if not 1 <= args.limit <= 1000:
        parser.error("--limit must be between 1 and 1000")

    try:
        trends = find_trends(args.date, args.limit, f"WhatsTrending/0.1 ({args.contact})")
    except (URLError, TimeoutError) as error:
        parser.exit(1, f"Wikimedia request failed for {args.date}: {error}\n")

    print(json.dumps({"project": PROJECT, "date": args.date.isoformat(), "trends": trends}, indent=2))


if __name__ == "__main__":
    main()
