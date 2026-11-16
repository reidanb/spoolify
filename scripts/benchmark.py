#!/usr/bin/env python3
"""
Reproducible analytics/import benchmark on synthetic listening history.

Generates a deterministic history (default 170,000 plays across 10 files, about the
size of a long-standing account), imports it into a temporary data directory and times
the queries behind the dashboard and Wrapped pages. Nothing outside the temporary
directory is touched.

Usage:
    python scripts/benchmark.py [--repo PATH] [--plays N] [--repeat N] [--json]

--repo points at a checkout to measure (default: this repository), so different
commits can be compared with the same generator, e.g. a `git archive` export.
"""

import argparse
import json
import os
import random
import shutil
import statistics
import sys
import tempfile
import time


def generate(directory, plays, files=10, seed=1):
    rng = random.Random(seed)
    artists = [f"Artist {i}" for i in range(3000)]
    start = 1420070400  # 2015-01-01T00:00:00Z
    per_file = plays // files
    paths = []
    n = 0
    for index in range(files):
        entries = []
        for _ in range(per_file):
            n += 1
            ts = time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(start + n * 1100 + rng.randint(0, 900)))
            entries.append({
                "ts": ts, "platform": "android", "ms_played": rng.randint(0, 300000), "conn_country": "GB",
                "master_metadata_track_name": f"Track {rng.randint(0, 40000)}",
                "master_metadata_album_artist_name": rng.choice(artists),
                "master_metadata_album_album_name": f"Album {rng.randint(0, 9000)}",
                "spotify_track_uri": f"spotify:track:{rng.randint(0, 40000):022d}",
                "skipped": rng.random() < 0.2,
            })
        path = os.path.join(directory, f"Streaming_History_Audio_{index}.json")
        with open(path, "w", encoding="utf-8") as f:
            json.dump(entries, f)
        paths.append(path)
    return paths


def timed(fn, repeat):
    samples = []
    for _ in range(repeat):
        started = time.perf_counter()
        fn()
        samples.append((time.perf_counter() - started) * 1000)
    return round(statistics.median(samples), 1)


def main():
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repo", default=os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
    parser.add_argument("--plays", type=int, default=170_000)
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--json", action="store_true", help="print results as JSON")
    args = parser.parse_args()

    work = tempfile.mkdtemp(prefix="spoolify_bench_")
    os.environ["SPOOLIFY_DATA_DIR"] = os.path.join(work, "data")
    sys.path.insert(0, os.path.abspath(args.repo))
    import db
    import importer
    import query_data as q

    files = generate(work, args.plays)
    conn = db.get_connection("bench")
    db.init_db(conn)

    results = {}
    started = time.perf_counter()
    for path in files:
        importer.import_file_stats(conn, path)
    results["import (s)"] = round(time.perf_counter() - started, 1)
    started = time.perf_counter()
    for path in files:
        importer.import_file_stats(conn, path)
    results["re-import, all duplicates (s)"] = round(time.perf_counter() - started, 1)

    years = [row[0] for row in q.get_yearly_stats(conn)]
    mid = years[len(years) // 2]
    queries = {
        "dashboard-summary set": lambda: [
            q.get_overall_stats(conn), q.get_listening_profile_data(conn), q.get_date_range(conn),
            q.get_peak_month(conn), q.get_unique_artist_count(conn), q.get_unique_track_count(conn),
            q.get_yearly_trend(conn),
        ],
        "monthly": lambda: q.get_monthly_stats(conn),
        "hourly": lambda: q.get_hourly_stats(conn),
        "yearly": lambda: q.get_yearly_stats(conn),
        "top-artists (25)": lambda: q.get_top_artists(conn, 25),
        "top-tracks (25)": lambda: q.get_top_tracks(conn, 25),
        "wrapped (default year)": lambda: q.get_wrapped(conn),
        f"filtered {mid}-01..{mid}-12": lambda: [
            q.get_overall_stats_filtered(conn, f"{mid}-01", f"{mid}-12"),
            q.get_monthly_stats_filtered(conn, f"{mid}-01", f"{mid}-12"),
            q.get_hourly_stats_filtered(conn, f"{mid}-01", f"{mid}-12"),
            q.get_top_artists_filtered(conn, 25, f"{mid}-01", f"{mid}-12"),
            q.get_top_tracks_filtered(conn, 25, f"{mid}-01", f"{mid}-12"),
        ],
    }
    for name, fn in queries.items():
        results[f"{name} (ms)"] = timed(fn, args.repeat)
    results["database size (MB)"] = round(os.path.getsize(db.get_db_path("bench")) / 1e6, 1)
    conn.close()
    shutil.rmtree(work, ignore_errors=True)

    if args.json:
        print(json.dumps(results))
    else:
        width = max(len(k) for k in results)
        for name, value in results.items():
            print(f"{name:<{width}}  {value}")


if __name__ == "__main__":
    main()
