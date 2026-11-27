"""Replay original and revised estimation against the same captured evidence."""
import argparse
from collections import Counter
import json
from pathlib import Path
import sqlite3
from statistics import median

from compare import comparisons, group_scenarios, native_track, read_journal, track, utc_ms
from db import init_db
from playback import Observation, reconcile, store_observation


def project(snapshot, version):
    with sqlite3.connect(":memory:") as conn:
        conn.row_factory = sqlite3.Row
        init_db(conn)
        conn.executemany("""
            INSERT INTO plays(id, ts, track_uri, track_name, artist_name, platform)
            VALUES (:id, :ts, :track_uri, :track_name, :artist_name, 'spotify-api')
        """, snapshot.get("recent", []))
        for row in snapshot["observations"]:
            store_observation(conn, Observation(**row), version=version)
        with conn:
            reconcile(conn)
        return dict(snapshot,
                    sessions=[dict(row) for row in conn.execute("SELECT * FROM playback_sessions")],
                    canonical=[dict(row) for row in conn.execute("SELECT * FROM listening_plays")],
                    links=[dict(row) for row in conn.execute("SELECT * FROM playback_links")],
                    candidates=[dict(row) for row in conn.execute("SELECT * FROM playback_candidates")],
                    intervals=[dict(row) for row in conn.execute("SELECT * FROM playback_intervals ORDER BY start_ms")])


def evidence_for(intervals, start, end):
    reasons = Counter()
    totals = Counter()
    for span in intervals:
        length = span["end_ms"] - span["start_ms"]
        overlap = min(end, span["end_ms"]) - max(start, span["start_ms"])
        if overlap <= 0:
            continue
        reasons[span["reason"]] += overlap
        for field in ("lower_ms", "best_ms", "upper_ms"):
            totals[field] += span[field] * overlap / length
        if span["session_id"] is None:
            totals["unobserved_ms"] += overlap
    return {"reasons_ms": dict(reasons), **{key: round(totals[key]) for key in ("lower_ms", "best_ms", "upper_ms", "unobserved_ms")}}


def episode_candidates(rows, projected, start, end):
    """Audit overlapping native track episodes and canonical events without assigning ties."""
    episodes = []
    for row in rows:
        if row["type"] != "sample":
            continue
        key = native_track(row)
        if not key[0]:
            continue
        at = utc_ms(row["utc"])
        playing = row["value"]["status"] == "Playing"
        if episodes and episodes[-1][0] == key:
            episodes[-1][2] = at
            episodes[-1][3] |= playing
        else:
            episodes.append([key, at, at, playing])
    episodes = [episode for episode in episodes if episode[3]]
    session_by_id = {row["id"]: row for row in projected["sessions"]}
    session_by_recent = {row["right_id"]: row["left_id"] for row in projected["links"] if row["kind"] == "session_recent"}
    by_episode = {i: set() for i in range(len(episodes))}
    by_event = {}
    for event in projected["canonical"]:
        event_id = event["id"]
        session = session_by_id.get(-event_id if event_id < 0 else session_by_recent.get(event_id))
        when = utc_ms(event["ts"])
        a, b = (session["start_ms"], session["end_ms"]) if session else (when, when)
        if b < start or a > end:
            continue
        key = track(event["track_name"], event["artist_name"])
        matching = {i for i, (identity, first, last, _) in enumerate(episodes) if key == identity and max(a, first) <= min(b, last)}
        by_event[event_id] = matching
        for match in matching:
            by_episode[match].add(event_id)
    unique = {i: events for i, events in by_episode.items() if len(events) == 1 and len(by_event[next(iter(events))]) == 1}
    return {
        "native_playing_episodes": len(episodes), "unique_matches": len(unique),
        "episodes_without_candidate": sum(not events for events in by_episode.values()),
        "episodes_with_multiple_exclusive_events": sum(sum(len(by_event[e]) == 1 for e in events) > 1 for events in by_episode.values()),
        "ambiguous_episodes": sum(bool(events) and i not in unique for i, events in by_episode.items()),
        "canonical_events_without_native_candidate": sum(not candidates for candidates in by_event.values()),
        "identity": "Native title/artist and observed interval; adjacent same-track repetitions require separate timeline review",
    }


def run(journal, snapshot, high_resolution):
    before = project(snapshot, 1)
    after = project(snapshot, 2)
    baseline = comparisons(journal, before, high_resolution, version=1)
    revision = comparisons(journal, after, high_resolution, version=2)
    results = {}
    for name, rows in group_scenarios(journal).items():
        limits = [utc_ms(row["utc"]) for row in rows if row["type"] in ("scenario_start", "scenario_end")]
        if len(limits) != 2:
            continue
        base, new = baseline[name], revision[name]
        lower, upper = new["reference_known_ms"], new["reference_upper_ms"]
        estimated = new["estimated_ms"]
        scores = None
        if lower > 0 and upper > 0 and estimated is not None:
            scores = [max(0, 1 - abs(estimated - value) / value) for value in (lower, upper)]
        latency = sorted(row["response_ms"] for row in snapshot["observations"]
                         if row.get("response_ms") and limits[0] <= row["observed_ms"] <= limits[1])
        target = 0.98 if name == "normal-mixed" else 0.95
        score = min(scores) if scores else None
        results[name] = {
            "target": target,
            "duration_target_met": None if score is None else score >= target,
            "response_latency_ms": {
                "samples": len(latency), "median": median(latency) if latency else None,
                "p95": latency[max(0, (95 * len(latency) + 99) // 100 - 1)] if latency else None,
                "maximum": max(latency, default=None),
            },
            "baseline": base, "revised": new,
            "baseline_episode_candidates": episode_candidates(rows, before, *limits),
            "revised_episode_candidates": episode_candidates(rows, after, *limits),
            "revised_interval_evidence": evidence_for(after["intervals"], *limits),
            "worst_case_accuracy_for_reference_range": None if score is None else round(score, 4),
        }
    return results


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("journal", type=Path)
    parser.add_argument("snapshot", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--high-resolution", action="store_true")
    args = parser.parse_args()
    result = run(read_journal(args.journal), json.loads(args.snapshot.read_text(encoding="utf-8-sig")), args.high_resolution)
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
