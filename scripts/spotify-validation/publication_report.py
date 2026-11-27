"""Correlate a native natural transition with an unfiltered history publication probe."""
import argparse
from collections import Counter
import json
from pathlib import Path

from compare import read_journal, utc_ms


def history_polls(path):
    raw = path.read_bytes()
    encoding = "utf-16" if raw.startswith((b"\xff\xfe", b"\xfe\xff")) else "utf-8-sig"
    return [json.loads(line) for line in raw.decode(encoding).splitlines() if line.startswith("{")]


def correlate(journal, snapshot, polls):
    rows = [row for row in journal if row.get("scenario") == "natural-track"]
    start = next((row for row in rows if row["type"] == "scenario_start"), None)
    end = next((row for row in rows if row["type"] == "scenario_end"), None)
    if not start or not end or not end["value"].get("transition_observed"):
        return {"result": "natural transition unconfirmed", "successful_polls": sum("events" in row for row in polls)}
    t0, t1 = utc_ms(start["utc"]), utc_ms(end["utc"])
    samples = [row for row in rows if row["type"] == "sample"]
    tied = Counter(row["track_uri"] for row in snapshot["observations"]
                   if t0 < row["observed_ms"] < t1 - 5000 and row["state"] == "playing")
    if not tied or (len(tied) > 1 and tied.most_common(2)[0][1] == tied.most_common(2)[1][1]):
        return {"result": "Playback State did not identify one natural track"}
    uri, n = tied.most_common(1)[0]
    if n <= sum(tied.values()) / 2:
        return {"result": "Playback State track identity was ambiguous"}
    last_track = (samples[-1]["value"]["title"], samples[-1]["value"]["artist"])
    last_sample_before_end = max(
        (utc_ms(row["utc"]) for row in samples
         if (row["value"]["title"], row["value"]["artist"]) != last_track),
        default=t1,
    )
    previous_missing = None
    seen = {}
    successful = [row for row in polls if "events" in row]
    for poll in successful:
        matching = [entry for entry in poll["events"] if entry["uri"] == uri and t0 <= entry["played_ms"] <= t1 + 120000]
        if not matching:
            previous_missing = poll["received_ms"]
        for entry in matching:
            stamp = entry["played_ms"]
            if stamp in seen:
                continue
            prior_cursor = poll.get("worker_cursor")
            sessions = [row for row in snapshot["sessions"] if row["track_uri"] == uri and row["closed"]
                        and row["start_ms"] - 1 <= stamp <= (row["end_bound_ms"] or row["end_ms"] + 5000)]
            captured = [row for row in snapshot.get("recent", []) if row["track_uri"] == uri and utc_ms(row["ts"]) == stamp]
            projected = {row["id"] for row in snapshot.get("canonical", [])}
            sampled = [row for row in snapshot["sessions"] if row["track_uri"] == uri and row["closed"]
                       and min(t1, row["end_ms"]) - max(t0, row["start_ms"]) >= (t1 - t0) * 0.6]
            separate_representation = len(sampled) == 1 and -sampled[0]["id"] in projected and any(row["id"] in projected for row in captured)
            seen[stamp] = {
                "persisted_history_rows": len(captured),
                "separate_canonical_representations": separate_representation,
                "played_at_minus_native_end_ms": stamp - t1,
                "played_at_minus_native_start_ms": stamp - t0,
                "first_positive_poll_minus_end_ms": poll["received_ms"] - last_sample_before_end,
                "last_negative_poll_minus_end_ms": None if previous_missing is None else previous_missing - t1,
                "ahead_of_worker_cursor_at_detection": None if prior_cursor is None else stamp > prior_cursor,
                "page_advertised_more_items": poll["next"], "response_relinked": entry.get("relinked"),
                "closed_same_uri_candidates_under_current_rule": len(sessions),
            }
    return {
        "result": "observed publication" if seen else "no matching event during successful probe window",
        "native_transition_receipt_window_ms": t1 - last_sample_before_end,
        "successful_polls": len(successful),
        "last_successful_poll_minus_end_ms": successful[-1]["received_ms"] - t1 if successful else None,
        "pages_with_more_items": sum(row["next"] for row in successful),
        "matching_events": list(seen.values()),
    }


def main():
    parser = argparse.ArgumentParser()
    for argument in ("journal", "snapshot", "polls", "output"):
        parser.add_argument(argument, type=Path)
    args = parser.parse_args()
    result = correlate(read_journal(args.journal), json.loads(args.snapshot.read_text(encoding="utf-8-sig")), history_polls(args.polls))
    args.output.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
