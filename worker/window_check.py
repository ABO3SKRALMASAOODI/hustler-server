"""The exact window of a clip a cutaway places is measured before it lands (#3192, p6845).

The editor looked at stock clip 2857199d at 2, 8, 14, 20, 26 and 30 s and placed seconds 6-9, which it
never saw: hair covers the lens there (the film went near-black at 33.3-33.6 s). The placed window is
read frame by frame (every 0.25 s) on two signals measured against the clip's own frames: brightness
and detail (Laplacian variance). A window that goes dark or loses its detail slides to the nearest
clean stretch of the same clip, of the same length, and the tool says what it did. No model, no
refusal: a clip with no clean stretch is placed as asked and the result names the seconds.
"""
import statistics

STEP_S = 0.25
SCAN_S = 0.5
DARK_LUMA = 30.0          # mean 8-bit luma under this is a near-black frame
LOST_DETAIL = 0.12        # Laplacian variance under this share of the clip's median: the lens is covered


def _measure(path):
    import cv2
    im = cv2.imread(path, cv2.IMREAD_GRAYSCALE)
    if im is None:
        return None
    im = cv2.resize(im, (160, int(160 * im.shape[0] / max(1, im.shape[1]))))
    return float(im.mean()), float(cv2.Laplacian(im, cv2.CV_64F).var())


def readings(frames):
    """{t: (luma, detail)} from [(t, path)]."""
    out = {}
    for t, path in frames:
        m = _measure(path)
        if m is not None:
            out[round(float(t), 3)] = m
    return out


def bad_times(reads, median_detail):
    floor = LOST_DETAIL * max(median_detail, 1e-6)
    return sorted(t for t, (luma, detail) in reads.items() if luma < DARK_LUMA or detail < floor)


def choose(reads, start, dur, clip_dur):
    """(start, bad seconds in the asked window). The asked start when its window is clean, else the
    nearest start of a window of the same length with no bad reading, else the asked start."""
    if not reads:
        return start, []
    med = statistics.median(d for _l, d in reads.values())
    bad = bad_times(reads, med)
    inside = [t for t in bad if start - 1e-3 <= t <= start + dur + 1e-3]
    if not inside:
        return start, []
    best = None
    s = 0.0
    while s + dur <= clip_dur + 1e-6:
        seen = [t for t in reads if s - 1e-3 <= t <= s + dur + 1e-3]
        if seen and not any(s - 1e-3 <= t <= s + dur + 1e-3 for t in bad):
            if best is None or abs(s - start) < abs(best - start):
                best = s
        s = round(s + SCAN_S, 3)
    return (round(best, 2) if best is not None else start), inside


def place(ctx, asset, start, dur, clip_dur, frames_fn):
    """(start, note) for a video window [start, start + dur] of `asset`. frames_fn(ctx, asset, times,
    width, tag) -> ([(i, path)], err), the tools' frame reader. Never raises."""
    try:
        start, dur, clip_dur = float(start or 0.0), float(dur), float(clip_dur or 0.0)
        if dur <= 0 or clip_dur <= 0:
            return start, ""
        times = set()
        t = start
        while t <= min(start + dur, clip_dur) + 1e-6:
            times.add(round(t, 3))
            t += STEP_S
        t = 0.0
        while t <= clip_dur - 0.05:
            times.add(round(t, 3))
            t += SCAN_S
        times = sorted(times)
        got, err = frames_fn(ctx, asset, times, 320, "wcheck")
        if err or not got:
            return start, ""
        reads = readings([(times[i], p) for i, p in got if 0 <= i < len(times)])
        new, inside = choose(reads, start, dur, clip_dur)
        if not inside:
            return start, ""
        where = f"{inside[0]:.2f}-{inside[-1]:.2f} s of the clip"
        if new != start:
            return new, (f" — the clip's {start:g}-{start + dur:g} s window goes dark or loses its "
                         f"picture at {where} (measured on its frames), so it plays {new:g}-{new + dur:g} s, "
                         "the nearest clean stretch")
        return start, (f" — the clip goes dark or loses its picture at {where} (measured) and has no "
                       "clean stretch this long: look at it, or use another clip")
    except Exception as exc:  # noqa: BLE001 - the window stands as asked
        print(f"[window_check] not measured: {str(exc)[:120]}", flush=True)
        return start, ""


def repeat_note(edl, asset_key, start, dur):
    """A note when this clip already covers another moment of the film: the viewer sees the same
    footage twice."""
    import os
    base = os.path.basename(str(asset_key or ""))
    seen = []
    for layer in ("inserts", "overlays"):
        for it in (edl or {}).get(layer) or []:
            if isinstance(it, dict) and os.path.basename(str(it.get("asset_key") or "")) == base:
                at = it.get("start", it.get("at_output_s"))
                try:
                    seen.append(f"{float(at):g} s")
                except (TypeError, ValueError):
                    seen.append("earlier")
    if not seen:
        return ""
    return (f"\nNote: this clip already plays at {', '.join(seen[:4])} of the film; the viewer sees the same "
            "footage again. A different clip for this cutaway (search_stock with what these words show, or "
            "another clip of the project) keeps each picture new.")
