"""Conservative playback interval classification, independent of storage."""

from dataclasses import dataclass

CLOCK_MS = 1500


@dataclass(frozen=True)
class Credit:
    start: int
    end: int
    lower: int
    best: int
    upper: int
    reason: str


@dataclass(frozen=True)
class Decision:
    split: bool
    before: Credit | None = None
    after: Credit | None = None


def bounded(start, end, best, reason, *, supported=False, upper=None):
    elapsed = max(0, end - start)
    best = min(elapsed, max(0, best))
    lower = max(0, best - CLOCK_MS) if supported else 0
    maximum = elapsed if upper is None else max(best, min(elapsed, upper))
    return Credit(start, end, lower, best, maximum, reason)


def fresh(previous, current):
    elapsed = current.observed_ms - previous.observed_ms
    return (0 < elapsed <= previous.interval_ms * 1.5 + 3000
            and max(previous.response_ms, current.response_ms) <= CLOCK_MS)


def recent_change(previous, current):
    changed = current.changed_ms
    if changed is not None and previous.observed_ms < changed <= current.observed_ms:
        return changed
    return None


def new_track_head(current, boundary, reference_start):
    if current.state != "playing" or boundary is None:
        return None
    elapsed = current.observed_ms - boundary
    if elapsed > 0 and abs(current.progress_ms - elapsed) <= CLOCK_MS:
        # Position agrees with Spotify's change timestamp. This is inferred evidence,
        # so a seek or another unreported state change can still invalidate it.
        return bounded(max(reference_start, boundary), current.observed_ms, current.progress_ms, "corroborated_track_start")
    return None


def transition(previous, current, boundary, repeat=False):
    end = boundary if boundary is not None else current.observed_ms
    tail = None
    if previous.state == "playing":
        elapsed = end - previous.observed_ms
        remaining = None if previous.track_length_ms is None else max(0, previous.track_length_ms - previous.progress_ms)
        natural = boundary is not None and remaining is not None and abs(remaining - elapsed) <= CLOCK_MS
        reason = "natural_repeat_tail" if repeat else "natural_transition_tail"
        tail = bounded(previous.observed_ms, end, min(remaining, elapsed) if natural else 0,
                       reason if natural else "unobserved_transition_tail", upper=remaining)
    head = new_track_head(current, boundary, previous.observed_ms) if current.track_uri else None
    return Decision(True, tail, head)


def classify(previous, current):
    start, end = previous.observed_ms, current.observed_ms
    elapsed = end - start
    if not fresh(previous, current):
        return Decision(True)
    playable = ("playing", "paused")
    if previous.state not in playable or current.state not in playable:
        if previous.state == "idle" and current.state == "playing":
            return Decision(True, after=new_track_head(current, recent_change(previous, current), start))
        return Decision(True)
    if previous.device_id != current.device_id:
        return Decision(True)
    changed = recent_change(previous, current)
    if previous.track_uri != current.track_uri:
        return transition(previous, current, changed)

    delta = current.progress_ms - previous.progress_ms
    both_playing = previous.state == current.state == "playing"
    if both_playing and delta < -CLOCK_MS:
        remaining = None if previous.track_length_ms is None else previous.track_length_ms - previous.progress_ms
        repeat_requested = current.repeat_mode == "track"
        repeat = (changed is not None and remaining is not None and new_track_head(current, changed, start) is not None
                  and abs(remaining - (changed - start)) <= CLOCK_MS * (2 if repeat_requested else 1))
        if repeat:
            return transition(previous, current, changed, repeat=True)
        return Decision(False, bounded(start, end, 0, "backward_seek_or_repeat"))
    if delta > elapsed + CLOCK_MS:
        return Decision(False, bounded(start, end, 0, "forward_seek_or_multiple_changes"))
    if both_playing:
        if delta <= 0:
            return Decision(False, bounded(start, end, 0, "stationary_or_stale_position"))
        consistent = abs(delta - elapsed) <= CLOCK_MS
        corroborated = consistent and current.changed_ms == previous.changed_ms and current.changed_ms is not None
        if not consistent and (changed is not None or previous.changed_ms is None or current.changed_ms != previous.changed_ms):
            return Decision(False, bounded(start, end, 0, "ambiguous_progress_after_change"))
        return Decision(False, bounded(start, end, delta, "continuous_progress" if consistent else "partial_progress",
                                       supported=corroborated, upper=delta + CLOCK_MS if corroborated else elapsed))
    if previous.state == current.state == "paused":
        return Decision(False, bounded(start, end, 0, "stable_pause", upper=0))
    if changed is None:
        return Decision(False, bounded(start, end, 0, "unverified_pause_boundary"))
    a, b = (start, changed) if previous.state == "playing" else (changed, end)
    if delta > 0 and delta <= b - a + CLOCK_MS:
        return Decision(False, bounded(a, b, delta, "partial_pause" if previous.state == "playing" else "partial_resume"))
    return Decision(False, bounded(start, end, 0, "ambiguous_pause_or_resume"))
