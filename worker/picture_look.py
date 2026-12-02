"""The rendered picture's look, measured from decoded frames: fine texture (grain), colour and tone.

The ask check reads screening sheets of 4x4 tiles. A subtle grain, a slight warm shift or eased
saturation cannot be seen at tile size, so a look request ("warm, sun-touched, subtle grain") was
judged by eye on thumbnails: p5873 (gate 1128) reopened its asks on 30 versions while the editor
pushed the grain to full strength. These numbers give the check what a look request changed, on the
full-resolution frames of the render itself.
"""
import subprocess

import numpy as np

SAMPLES = 6


def _frame(path, t, width, height):
    raw = subprocess.run(
        ["ffmpeg", "-v", "error", "-nostdin", "-ss", f"{max(0.0, t):.3f}", "-i", path,
         "-frames:v", "1", "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        capture_output=True, timeout=60).stdout
    if len(raw) != width * height * 3:
        return None
    return np.frombuffer(raw, np.uint8).reshape(height, width, 3).astype(np.float32)


def _box3(y):
    p = np.pad(y, 1, mode="edge")
    h = p[:, :-2] + p[:, 1:-1] + p[:, 2:]
    return (h[:-2] + h[1:-1] + h[2:]) / 9.0


def frame_numbers(rgb):
    r, g, b = rgb[..., 0], rgb[..., 1], rgb[..., 2]
    y = 0.299 * r + 0.587 * g + 0.114 * b
    resid = y - _box3(y)
    bs = 16
    hh, ww = (y.shape[0] // bs) * bs, (y.shape[1] // bs) * bs
    blocks = resid[:hh, :ww].reshape(hh // bs, bs, ww // bs, bs).std(axis=(1, 3))
    tone = y[:hh, :ww].reshape(hh // bs, bs, ww // bs, bs).mean(axis=(1, 3))
    # Grain shows in the even mid-tones; edges and crushed blacks or clipped whites hide or fake it.
    mid = blocks[(tone > 30) & (tone < 225)]
    mx = rgb.max(axis=2)
    sat = np.where(mx > 1, (mx - rgb.min(axis=2)) / np.maximum(mx, 1), 0.0)
    return {
        "grain": float(np.percentile(mid if mid.size else blocks, 25)),
        "warmth": float(r.mean() - b.mean()),
        "saturation": float(sat.mean() * 100),
        "contrast": float(np.percentile(y, 95) - np.percentile(y, 5)),
        "brightness": float(y.mean()),
    }


def measure(path, duration_s, width, height, samples=SAMPLES):
    """Median look numbers over evenly spaced frames, with the times read. None when nothing decodes."""
    dur = float(duration_s or 0)
    if dur <= 0 or not width or not height:
        return None
    times = [round(dur * (i + 0.5) / samples, 2) for i in range(samples)]
    rows = []
    for t in times:
        rgb = _frame(path, t, int(width), int(height))
        if rgb is not None:
            rows.append(frame_numbers(rgb))
    if not rows:
        return None
    out = {k: round(float(np.median([r[k] for r in rows])), 2) for k in rows[0]}
    out["frames"] = len(rows)
    out["times_s"] = times
    out["size"] = [int(width), int(height)]
    return out


def compare(now, before):
    """The look now beside the look at the request's start, with the change of each number."""
    if not isinstance(now, dict):
        return None
    keys = ("grain", "warmth", "saturation", "contrast", "brightness")
    row = {"now": {k: now.get(k) for k in keys}, "measured_on": f"{now.get('frames')} full-resolution frames"}
    if isinstance(before, dict) and before.get("size") == now.get("size"):
        row["at_request_start"] = {k: before.get(k) for k in keys}
        change = {}
        for k in keys:
            a, b = before.get(k), now.get(k)
            if isinstance(a, (int, float)) and isinstance(b, (int, float)):
                change[k] = round(b - a, 2)
                if k in ("grain", "saturation", "contrast") and a > 0:
                    change[k + "_pct"] = round(100 * (b - a) / a, 1)
        row["change"] = change
    row["scale"] = ("grain: luma residual σ in mid-tone 16 px blocks (a clean digital picture ≈0.5-1.5, "
                    "light film grain ≈+0.5-1.5 above its source, heavy grain ≥+3); warmth: mean R−B in 0-255 "
                    "(positive is warm); saturation: mean HSV saturation %; contrast: luma p95−p5; brightness: mean luma")
    return row
