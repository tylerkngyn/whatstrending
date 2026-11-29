"""Scan English Wikipedia traffic and rank daily spikes."""
import argparse
import bz2
import json
import os
import shutil
import sqlite3
import tempfile
from contextlib import closing
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from statistics import median
from urllib.error import HTTPError
from urllib.parse import quote
from urllib.request import Request, urlopen

PROJECT = "en.wikipedia.org"
BASELINE_DAYS = 28
API = "https://wikimedia.org/api/rest_v1/metrics/pageviews"
DUMPS = "https://dumps.wikimedia.org/other/pageview_complete"


def request(url, agent):
    return urlopen(Request(url, headers={"User-Agent": agent}), timeout=90)


def namespace_prefixes(agent):
    url = f"https://{PROJECT}/w/api.php?action=query&meta=siteinfo&siprop=namespaces%7Cnamespacealiases&format=json"
    with request(url, agent) as response:
        info = json.load(response)["query"]
    names = list(info["namespaces"].values()) + info["namespacealiases"]
    return {name[key].replace(" ", "_").casefold() for name in names if name["id"]
            for key in ("*", "canonical") if name.get(key)}


def article_rows(stream, prefixes):
    for row in stream:
        if not row.startswith(b"en.wikipedia "):
            continue
        _, raw_title, page_id, _, views, _ = row.split()
        if raw_title in (b"-", b"Main_Page"):
            continue
        title = raw_title.decode("utf-8")
        if ":" in title and title.partition(":")[0].casefold() in prefixes:
            continue
        yield title, int(views), int(page_id != b"null")


def daily_index(day, cache, agent, dump=None):
    """Publish a reusable SQLite index only after consuming the whole dump."""
    cache.mkdir(parents=True, exist_ok=True)
    index = cache / f"{day}-v2.sqlite"
    if index.exists() and dump is None:
        return index
    prefixes = namespace_prefixes(agent)
    with tempfile.TemporaryDirectory(dir=cache) as staging:
        folder = Path(staging)
        if dump is None:
            dump = folder / "daily.bz2"
            url = f"{DUMPS}/{day:%Y}/{day:%Y-%m}/pageviews-{day:%Y%m%d}-user.bz2"
            with request(url, agent) as response, dump.open("wb") as output:
                shutil.copyfileobj(response, output)
        database = folder / "daily.sqlite"
        with closing(sqlite3.connect(database)) as db, bz2.open(dump) as data:
            db.execute("CREATE TABLE traffic(title TEXT PRIMARY KEY, views INTEGER NOT NULL, identified INTEGER NOT NULL) WITHOUT ROWID")
            db.executemany("INSERT INTO traffic VALUES (?, ?, ?) ON CONFLICT(title) DO UPDATE SET views=views+excluded.views, identified=max(identified,excluded.identified)",
                           article_rows(data, prefixes))
            db.execute("DELETE FROM traffic WHERE identified=0")
            if not db.execute("SELECT 1 FROM traffic LIMIT 1").fetchone():
                raise ValueError("Dump contains no English Wikipedia articles")
            db.execute("CREATE INDEX by_views ON traffic(views DESC, title)")
            db.commit()
        os.replace(database, index)
    return index


def api_history(title, days, agent):
    url = (f"{API}/per-article/{PROJECT}/all-access/user/{quote(title, safe='')}"
           f"/daily/{days[0]:%Y%m%d}/{days[-1]:%Y%m%d}")
    try:
        with request(url, agent) as response:
            items = json.load(response)["items"]
    except HTTPError as error:
        if error.code == 404:
            return {}
        raise
    return {item["timestamp"][:8]: item["views"] for item in items}


def find_trends(target, limit, agent, cache, dump=None, bulk_history=False):
    target_index = daily_index(target, cache, agent, dump)
    days = [target - timedelta(days=i) for i in range(BASELINE_DAYS, 0, -1)]
    with closing(sqlite3.connect(target_index)) as db:
        scanned = db.execute("SELECT count(*) FROM traffic").fetchone()[0]
        candidates = db.execute("SELECT title, views FROM traffic WHERE views >= 1000 "
                                "ORDER BY views DESC, title LIMIT ?", (limit or -1,)).fetchall()
    histories = {title: [] for title, _ in candidates}
    if bulk_history:
        for day in days:
            with closing(sqlite3.connect(daily_index(day, cache, agent))) as db:
                for title in histories:
                    row = db.execute("SELECT views FROM traffic WHERE title=?", (title,)).fetchone()
                    if row:
                        histories[title].append(row[0])
    results = []
    missing = 0
    for rank, (title, views) in enumerate(candidates, 1):
        counts = histories[title]
        if not bulk_history:
            history = api_history(title, days, agent)
            counts = [history[f"{day:%Y%m%d}"] for day in days if f"{day:%Y%m%d}" in history]
        if len(counts) != BASELINE_DAYS:
            missing += 1
            continue
        baseline = median(counts)
        excess = views - baseline
        if views >= 3 * baseline and excess >= 1000:
            results.append(dict(article=title.replace("_", " "), traffic_rank=rank, views=views,
                                baseline=baseline, excess_views=excess,
                                multiplier=views / baseline if baseline else None,
                                url=f"https://{PROJECT}/wiki/{quote(title, safe='')}"))
    excess_order = sorted(results, key=lambda r: (-r["excess_views"], r["article"]))
    multiplier_order = sorted((r for r in excess_order if r["multiplier"] is not None),
                              key=lambda r: -r["multiplier"])
    return dict(project=PROJECT, date=target.isoformat(), articles_scanned=scanned,
                traffic_pool=min(limit or scanned, scanned), histories_checked=len(candidates),
                incomplete_histories=missing, by_multiplier=multiplier_order, by_excess_views=excess_order)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--date", type=date.fromisoformat,
                        default=datetime.now(timezone.utc).date() - timedelta(days=2))
    parser.add_argument("--limit", default="20", help="Top N by target-day views, or all")
    parser.add_argument("--contact", required=True, help="Contact email or website")
    parser.add_argument("--cache", type=Path, default=Path.home() / ".cache" / "whatstrending")
    parser.add_argument("--dump", type=Path, help="Local user dump for the selected day")
    parser.add_argument("--bulk-history", action="store_true", help="Build reusable historical daily indexes")
    args = parser.parse_args()
    limit = None
    if args.limit != "all":
        if not args.limit.isascii() or not args.limit.isdigit() or int(args.limit) < 1:
            parser.error("--limit must be a positive integer or all")
        limit = int(args.limit)
    try:
        report = find_trends(args.date, limit, f"WhatsTrending/0.2 ({args.contact})",
                             args.cache, args.dump, args.bulk_history or limit is None)
    except (OSError, ValueError, EOFError, sqlite3.Error) as error:
        parser.exit(1, f"Scan failed for {args.date}: {error}\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    main()
