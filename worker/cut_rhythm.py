"""Build a chronological recap from measured shots in one timeline write."""
import bisect
import math

from timeline import Timeline
from word_edges import merge_spans


def plan(index, ranges, target, cadence, speed=()):
    # Each narrative passage earns a share of the finished duration. Select
    # an actual picture window in each slot; touching keeps make no new cut.
    passages = [Timeline([span], speed=speed) for span in ranges]
    available = sum(p.out_duration for p in passages)
    fraction = min(1., target / available)
    shots = sorted((float(s["start"]), float(s["end"])) for s in index.get("shots") or [])
    starts = [s for s, _ in shots]
    # ASR can give two simultaneous speakers overlapping words. A shared
    # boundary must clear both intervals, without merging touching words.
    words = []
    for a, b in sorted((float(w["t0"]), float(w["t1"])) for w in index.get("words") or []):
        if words and a < words[-1][1]:
            words[-1][1] = max(b, words[-1][1])
        else:
            words.append([a, b])
    word_starts = [s for s, _ in words]

    def whole_boundary(t, lo, hi):
        pos = bisect.bisect_right(word_starts, t) - 1
        if pos >= 0:
            a, b = words[pos]
            if a < t < b:
                choices = [edge for edge in (a, b) if lo <= edge <= hi]
                return min(choices, key=lambda edge: abs(edge - t), default=None)
        return t

    keep = []
    for passage in passages:
        length = passage.out_duration * fraction
        slots = max(1, round(length / cadence))
        actual = 0.
        for n in range(slots):
            lo_out = passage.out_duration * n / slots
            hi_out = passage.out_duration * (n + 1) / slots
            lo, hi = passage.out_to_src(lo_out), passage.out_to_src(hi_out)
            want = min(hi_out - lo_out, 1.25 * cadence, max(min(cadence / 2, length / slots),
                       (n + 1) * length / slots - actual))
            first = max(0, bisect.bisect_right(starts, lo) - 1)
            candidates = [(max(a, lo), min(b, hi)) for a, b in
                          shots[first:bisect.bisect_left(starts, hi)] if b > lo]
            a, b = max(candidates, key=lambda pair: pair[1] - pair[0], default=(lo, hi))
            middle = (passage.src_to_out(a) + passage.src_to_out(b)) / 2
            start = max(lo_out, min(hi_out - want, middle - want / 2))
            a = whole_boundary(passage.out_to_src(start), lo, hi)
            if a is None:
                continue
            end = min(hi_out, passage.src_to_out(a) + want)
            b = whole_boundary(passage.out_to_src(end), a + .05, hi)
            if b is not None and b >= a + .05:
                keep.append([a, b])
                actual += passage.src_to_out(b) - passage.src_to_out(a)
    return merge_spans(keep)


def set_cut_rhythm(ctx, target_s, shot_s, story_ranges=None):
    import agent_tools
    edl = ctx.latest_edl()["json"]
    try:
        target, cadence = float(target_s), float(shot_s)
        if not all(math.isfinite(v) and v >= .05 for v in (target, cadence)):
            raise ValueError("target_s and shot_s are positive seconds (at least 0.05)")
        spans = [[max(0., float(a)), min(ctx.duration, float(b))]
                 for a, b in (story_ranges or [[0., ctx.duration]])]
        ranges = merge_spans([s for s in spans if s[1] >= s[0] + .05])
    except (ValueError, TypeError) as exc:
        return f"Could not read the requested timing: {exc}"
    if not ranges:
        return "There is no source footage inside those passages."
    inserts = sum(float(item["duration_s"]) for item in edl.get("inserts") or [])
    keep = plan(ctx.index, ranges, max(.05, target - inserts), cadence, edl.get("speed") or [])
    if not keep:
        return "There is less than one usable picture window in those passages."
    return agent_tools._write_keep(ctx, keep, f"recap built from {len(keep)} source windows "
                                  f"at a requested {cadence:g}s rhythm", snap_to_words=False)
