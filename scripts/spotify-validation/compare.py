"""Compare independent GSMTC evidence, sampled API evidence and Spoolify's SQLite projection."""

import argparse
from collections import defaultdict
from datetime import datetime
import json
from pathlib import Path
import sqlite3
import subprocess
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
from db import init_db  # noqa: E402
from playback import Observation, store_observation  # noqa: E402

WORKER = "spoolify-playback-validation-sync"
SNAPSHOT = """
import json, sqlite3, sys
conn = sqlite3.connect("file:/app/data/reidan/spoolify.db?mode=ro", uri=True)
conn.row_factory = sqlite3.Row
since, until = {since}, {until}
earliest = conn.execute("SELECT MIN(start_ms) FROM playback_sessions WHERE end_ms >= ? AND start_ms <= ?", (since, until+35000)).fetchone()[0]
lower = min(since-180000, earliest-3000) if earliest is not None else since-180000
def rows(sql, args=()):
    return [dict(row) for row in conn.execute(sql, args)]
print(json.dumps({{
 "observations": rows("SELECT * FROM playback_observations WHERE observed_ms BETWEEN ? AND ? ORDER BY observed_ms", (lower,until+35000)),
 "sessions": rows("SELECT * FROM playback_sessions WHERE start_ms <= ? AND end_ms >= ?", (until+35000,lower)),
 "recent": rows("SELECT id,ts,track_name,artist_name,track_uri FROM plays WHERE platform='spotify-api' AND ts BETWEEN ? AND ?", ({start_iso!r},{end_iso!r})),
 "canonical": rows("SELECT * FROM listening_plays WHERE "
                   "(platform IN ('spotify-api','spotify-playback') OR duration_quality='estimated') "
                   "AND ts BETWEEN ? AND ?", ({start_iso!r},{end_iso!r})),
 "links": rows("SELECT * FROM playback_links"),
 "candidates": rows("SELECT * FROM playback_candidates")
}}))
"""


def utc_ms(stamp):
    return round(datetime.fromisoformat(stamp.replace("Z", "+00:00")).timestamp() * 1000)


def track(name, artist):
    return tuple(" ".join((value or "").casefold().split()) for value in (name, artist))


def native_track(row):
    return track(row["value"].get("title"), row["value"].get("artist"))


def read_journal(path):
    with path.open(encoding="utf-8-sig") as stream:
        return [json.loads(line) for line in stream if line.strip()]


def read_snapshot(journal):
    start = next(row["utc"] for row in journal if row["type"] == "run_start")
    end = next(row["utc"] for row in reversed(journal) if row["type"] in ("run_end", "scenario_end"))
    script = SNAPSHOT.format(since=utc_ms(start), until=utc_ms(end), start_iso=start[:19], end_iso=end[:19] + "~")
    out = subprocess.run(["docker", "exec", "-i", WORKER, "python", "-"], input=script, text=True, capture_output=True, check=True)
    snapshot = json.loads(out.stdout)
    snapshot["requests"] = []
    for worker in (WORKER, WORKER + "-adaptive", WORKER + "-5s"):
        logs = subprocess.run(["docker", "logs", worker], text=True, capture_output=True, check=False)
        if logs.returncode == 0:
            for line in logs.stdout.splitlines():
                if line.startswith('{"type": "spotify_request"'):
                    snapshot["requests"].append(json.loads(line))
    return snapshot


def group_scenarios(journal):
    groups = defaultdict(list)
    for row in journal:
        if row.get("scenario"):
            groups[row["scenario"]].append(row)
    return groups


def native_reference(rows):
    estimates = defaultdict(float)
    uncertainty = 0.0
    transitions = []
    samples = [row for row in rows if row["type"] == "sample"]
    missing = [row for row in rows if row["type"] == "unobservable"]
    uncertain_controls = [
        (row["requested_elapsed_ms"], row["observation_deadline_ms"])
        for row in confirmations(rows)
        if row["accepted"] and not row["action"].startswith("sidecar_")
    ]
    base = [row for row in rows if row["type"] in ("scenario_start", "scenario_end")]
    if len(base) == 2 and samples:
        uncertainty += max(0, samples[0]["elapsed_ms"] - base[0]["elapsed_ms"])
        uncertainty += max(0, base[1]["elapsed_ms"] - samples[-1]["elapsed_ms"])
    for old, new in zip(samples, samples[1:]):
        a, b = old["value"], new["value"]
        elapsed = new["elapsed_ms"] - old["elapsed_ms"]
        key = native_track(new)
        clean = not any(old["elapsed_ms"] < op["elapsed_ms"] <= new["elapsed_ms"] for op in missing)
        clean = clean and not any(a < new["elapsed_ms"] and b > old["elapsed_ms"] for a, b in uncertain_controls)
        near_reset = a.get("end_ms", 0) > 0 and a["end_ms"] - a["position_ms"] < 2000 and b["position_ms"] < 1500
        if key != native_track(old) or near_reset:
            transitions.append({"utc_ms": utc_ms(new["utc"]), "to": key, "uncertain_ms": round(elapsed)})
            clean = False
        if not clean or elapsed > 1000 or not key[0] or a["status"] != b["status"] or a["status"] not in ("Playing", "Paused"):
            uncertainty += elapsed
        elif a["status"] == "Playing":
            # Native notifications bracket state changes. The timeline is application-supplied.
            # A published seek or an interval with incompatible positions is left uncertain.
            delta = b["position_ms"] - a["position_ms"]
            if b["timeline_updated"] != a["timeline_updated"] and (delta < -500 or delta > elapsed + 1500):
                uncertainty += elapsed
            else:
                estimates[key] += elapsed
    return estimates, uncertainty, transitions


def confirmations(rows):
    samples = [row for row in rows if row["type"] == "sample"]
    operations = [row for row in rows if row["type"] == "command_requested"]
    confirmations = []
    responses = [row for row in rows if row["type"] == "command_response"]
    for index, command in enumerate(operations):
        when = command["elapsed_ms"]
        before = [row for row in samples if row["elapsed_ms"] <= when]
        end = min(when + 5000, operations[index + 1]["elapsed_ms"] if index + 1 < len(operations) else when + 5000)
        after = [row for row in samples if when < row["elapsed_ms"] <= end]
        action, value = command["value"]["action"], command["value"]["value"]

        def matches(row):
            sample = row["value"]
            if action in ("play", "pause"):
                return sample["status"] == {"play": "Playing", "pause": "Paused"}[action] and (
                    not before or before[-1]["value"]["status"] != sample["status"]
                )
            if action in ("next", "previous"):
                return bool(before and native_track(row) != native_track(before[-1]))
            if action == "seek":
                anchor = before[-1] if before else (after[0] if after and after[0] is not row else None)
                if not anchor or native_track(anchor) != native_track(row):
                    return False
                earlier = anchor["value"]
                moved = abs(earlier["position_ms"] - value * 1000) >= 2000
                return bool(moved and abs(sample["position_ms"] - value * 1000) < 2000)
            if action == "repeat":
                return sample.get("repeat") == {0: "None", 1: "Track", 2: "List"}.get(int(value))
            if action == "shuffle":
                return sample.get("shuffle") == bool(value)
            return False

        observed = next((sample for sample in after if matches(sample)), None)
        lower = None
        if observed:
            last_before_effect = max((sample["elapsed_ms"] for sample in after if sample["elapsed_ms"] < observed["elapsed_ms"]), default=when)
            lower = round(last_before_effect - when)
        reply = next((row for row in responses if when <= row["elapsed_ms"] <= end and row["value"]["action"] == action), None)
        confirmations.append({
            "action": action, "request_utc": command["utc"], "effect_observed": observed is not None,
            "accepted": bool(reply and reply["value"]["accepted"]),
            "requested_elapsed_ms": when, "observation_deadline_ms": observed["elapsed_ms"] if observed else end,
            "latency_min_ms": lower, "latency_max_ms": None if not observed else round(observed["elapsed_ms"] - when),
        })
    return confirmations


def match_events(transitions, events):
    """Use track labels and a bounded time window, preserving one-to-many ambiguity."""
    by_native = defaultdict(set)
    by_event = defaultdict(set)
    for index, transition in enumerate(transitions):
        if not transition["to"][0]:
            continue
        for event in events:
            if (track(event["track_name"], event["artist_name"]) == tuple(transition["to"]) and
                    abs(utc_ms(event["ts"]) - transition["utc_ms"]) <= 5000):
                by_native[index].add(event["id"])
                by_event[event["id"]].add(index)
    matched = sum(len(ids) == 1 and len(by_event[next(iter(ids))]) == 1 for ids in by_native.values())
    plausible = sum(bool(item["to"][0]) for item in transitions)
    return {"unique_transition_matches": matched, "transition_without_candidate": plausible - len(by_native),
            "ambiguous_transitions": len(by_native) - matched}

def replay(observations, *, version=1):
    """Yield credited intervals with identity from the production estimator in an isolated in-memory DB."""
    if not observations:
        return []
    db = sqlite3.connect(":memory:")
    try:
        init_db(db)
        credited = []
        last = None
        for row in observations:
            observation = Observation(**row)
            before = db.execute("SELECT id,listened_ms FROM playback_sessions WHERE closed = 0").fetchone()
            store_observation(db, observation, version=version)
            if before and last is not None:
                amount = db.execute("SELECT listened_ms FROM playback_sessions WHERE id=?", (before[0],)).fetchone()[0] - before[1]
                if amount:
                    credited.append((last, observation.observed_ms, amount, before[0], track(observation.track_name, observation.artist_name)))
            last = observation.observed_ms
        if version != 1:
            return [
                (start, end, best, session, track(title, artist))
                for start, end, best, session, title, artist in db.execute("""
                    SELECT i.start_ms, i.end_ms, i.best_ms, i.session_id, s.track_name, s.artist_name
                    FROM playback_intervals i JOIN playback_sessions s ON s.id = i.session_id
                    WHERE i.best_ms > 0
                """)
            ]
        return credited
    finally:
        db.close()


def clip_credits(credits, start, end, eligible=None):
    totals = defaultdict(float)
    for a, b, amount, session, key in credits:
        if eligible is not None and session not in eligible:
            continue
        overlap = max(0, min(end, b) - max(start, a))
        if overlap:
            totals[key] += amount * overlap / (b - a)
    return totals


def downsample_native(samples, interval, adaptive=False):
    """Use native positions when published, with a distinct label from API counterfactuals."""
    last = None
    due = 0
    previous = None
    observations = []
    for sample in samples:
        at = utc_ms(sample["utc"])
        if at < due or at == last:
            continue
        value = sample["value"]
        key = native_track(sample)
        state = value["status"].lower()
        if state not in ("playing", "paused") or not key[0]:
            state = "idle"
        end = value.get("end_ms", 0)
        position = value["position_ms"]
        next_seconds = interval
        if adaptive:
            next_seconds = 30 if state == "paused" else 60 if state == "idle" else interval
            if state == "playing" and 0 < end - position <= 25000:
                next_seconds = 5
        # Project a fixed published timeline from its last update only while playing.
        # Cap the projection at track length and discard stale projections over 15 s.
        updated = utc_ms(value["timeline_updated"])
        age = at - updated
        if state == "playing" and 0 <= age <= 15000 and end > position:
            position = min(end, position + age)
        observation = Observation(at, state, next_seconds * 1000, "native",
                                  repr(key), value.get("title"), value.get("artist"), value.get("album"),
                                  round(position), None, round(end))
        if previous is not None and observation.observed_ms <= previous.observed_ms:
            continue
        observations.append(vars(observation))
        previous = observation
        last, due = at, at + next_seconds * 1000
    return observations


def downsample_api(observations, interval, adaptive=False):
    due = 0
    selected = []
    for row in observations:
        observed = row["observed_ms"]
        if row["state"] == "gap":
            selected.append(row)
            continue
        if observed < due:
            continue
        pace = interval
        if adaptive:
            pace = {"paused": 30, "idle": 60, "unavailable": 60}.get(row["state"], interval)
            if row["state"] == "playing" and row.get("track_length_ms") is not None and 0 <= row["track_length_ms"] - row["progress_ms"] <= 25000:
                pace = 5
        selected.append(dict(row, interval_ms=pace * 1000))
        due = observed + pace * 1000
    return selected


def comparisons(journal, snapshot, high_resolution_api=False, *, version=1):
    samples = [row for row in journal if row["type"] == "sample"]
    replayed = replay(snapshot.get("observations", []), version=version)
    linked = {(row["kind"], row["left_id"]): row["right_id"] for row in snapshot.get("links", [])}
    candidates = snapshot.get("candidates", [])
    withheld = {row["left_id"] for row in candidates if row["kind"].startswith("session_") and
                (row["kind"], row["left_id"]) not in linked}
    superseded = {session for (kind, session), _ in linked.items() if kind == "session_archive"}
    superseded |= {session for (kind, session), recent_id in linked.items() if kind == "session_recent" and ("recent_archive", recent_id) in linked}
    eligible = {row["id"] for row in snapshot.get("sessions", [])} - withheld - superseded
    experiments = {str(seconds): replay(downsample_native(samples, seconds), version=version) for seconds in (5, 10, 15, 30)}
    experiments["adaptive"] = replay(downsample_native(samples, 15, adaptive=True), version=version)
    api_experiments = {}
    if high_resolution_api:
        for cadence in (5, 10, 15, 30, "adaptive"):
            observations = downsample_api(snapshot.get("observations", []), 15 if cadence == "adaptive" else cadence, cadence == "adaptive")
            api_experiments[str(cadence)] = (replay(observations, version=version), observations)
    report = {}
    for name, rows in group_scenarios(journal).items():
        starts = [row for row in rows if row["type"] == "scenario_start"]
        ends = [row for row in rows if row["type"] == "scenario_end"]
        if not starts or not ends:
            report[name] = {"result": "incomplete"}
            continue
        start, end = utc_ms(starts[0]["utc"]), utc_ms(ends[-1]["utc"])
        expected, uncertain, transitions = native_reference(rows)
        known = sum(expected.values())
        estimates = clip_credits(replayed, start, end, eligible)
        estimated = sum(estimates.values())
        if not snapshot.get("observations"):
            estimated = None

        def events(key):
            return [row for row in snapshot.get(key, []) if start <= utc_ms(row["ts"]) <= end]

        canon = events("canonical")
        canon.sort(key=lambda row: utc_ms(row["ts"]))
        recent = events("recent")
        api_tracks = {track(row["track_name"], row["artist_name"]) for row in canon}
        windows_tracks = set(expected) | {tuple(row["to"]) for row in transitions if row["to"][0]}
        canonical_groups = defaultdict(list)
        for row in canon:
            canonical_groups[row["track_uri"]].append(row)
        canonical_dupes = sum(
            1 for group in canonical_groups.values() for before, after in zip(group, group[1:])
            if abs(utc_ms(after["ts"]) - utc_ms(before["ts"])) <= 1000
        )
        distance = None if estimated is None else max(known - estimated, estimated - (known + uncertain), 0)
        offline = {}
        for cadence, (credits, observations) in api_experiments.items():
            replayed_ms = sum(clip_credits(credits, start, end).values())
            offline[cadence] = {
                "estimated_ms": round(replayed_ms),
                "error_outside_reference_ms": round(max(known - replayed_ms, replayed_ms - (known + uncertain), 0)),
                "selected_samples": sum(start <= row["observed_ms"] <= end and row["state"] != "gap" for row in observations),
            }
        report[name] = {
            "reference_known_ms": round(known), "reference_upper_ms": round(known + uncertain),
            "reference_uncertain_ms": round(uncertain), "expected_nominal": starts[0]["value"].get("expected"),
            "estimated_ms": None if estimated is None else round(estimated),
            "absolute_error_outside_reference_ms": None if distance is None else round(distance),
            "percentage_error_outside_reference": None if distance is None or known <= 0 else round(100 * distance / known, 2),
            "native_transition_candidates": len(transitions), "canonical_events_in_window": len(canon),
            "canonical_transition_matching": match_events(transitions, canon),
            "recent_transition_matching": match_events(transitions, recent),
            "control_confirmations": confirmations(rows),
            "recent_events_in_window": len(recent),
            "unmatched_native_track_metadata": len(windows_tracks - api_tracks) if canon else len(windows_tracks),
            "unexpected_canonical_track_metadata": len(api_tracks - windows_tracks),
            "same_uri_events_within_one_second": canonical_dupes,
            "track_misattribution_candidates_ms": round(sum(value for key, value in estimates.items() if key not in windows_tracks)),
            "reconciled_recent_events": sum(("recent_archive", row["id"]) in linked for row in recent),
            "reconciled_sample_sessions": sum(row["id"] in eligible and ("session_recent", row["id"]) in linked
                                               for row in snapshot.get("sessions", []) if start <= row["end_ms"] <= end),
            "commands_accepted": sum(row["value"].get("accepted", False) for row in rows if row["type"] == "command_response"),
            "commands_unconfirmed_or_rejected": sum(not row["value"].get("accepted", False) for row in rows if row["type"] == "command_response"),
            "api_requests": sum(start <= row["utc_ms"] <= end for row in snapshot.get("requests", [])),
            "api_requests_by_endpoint": {
                endpoint: sum(row["endpoint"] == endpoint and start <= row["utc_ms"] <= end for row in snapshot.get("requests", []))
                for endpoint in sorted({row["endpoint"] for row in snapshot.get("requests", [])})
            },
            "api_playback_observations": sum(start <= row["observed_ms"] <= end for row in snapshot.get("observations", [])),
            "offline_api_sampling": offline,
            "offline_native_downsample_estimated_ms": {
                cadence: round(sum(clip_credits(credits, start, end).values())) for cadence, credits in experiments.items()
            },
        }
    return report


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("journal", type=Path)
    parser.add_argument("--snapshot", type=Path, help="Use an existing extracted or fixture snapshot.")
    parser.add_argument("--save-snapshot", type=Path, help="Save the queried evidence locally.")
    parser.add_argument("--output", type=Path, required=True)
    parser.add_argument("--high-resolution-api", action="store_true", help="Replay an API capture taken at five seconds while active.")
    args = parser.parse_args()
    journal = read_journal(args.journal)
    snapshot = json.loads(args.snapshot.read_text(encoding="utf-8-sig")) if args.snapshot else read_snapshot(journal)
    if args.save_snapshot:
        args.save_snapshot.write_text(json.dumps(snapshot, indent=2), encoding="utf-8")
    result = {"reference": "GSMTC observations with uncertain intervals excluded from point accuracy",
              "offline": "Native projections and replayed API observations are labelled separately. Replays cannot reconstruct missing upstream samples.",
              "event_matches": "Track/time candidates, with boundary or metadata ambiguity retained",
              "scenarios": comparisons(journal, snapshot, args.high_resolution_api)}
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
