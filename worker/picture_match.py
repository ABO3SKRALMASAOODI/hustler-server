"""Where each shot of a reference edit sits in a long source: picture match.

#2947 p6751 (11 Dec): a customer uploaded a 60 s fan edit and the full 97.7 min
film (1732 shots) and asked for it shot for shot. The agent's only searches
were a model reading sampled stills (find_visual_moments, look_at); they missed
the web-failing and suit-in-the-bin scenes, the agent told the customer they
were not in the movie, and 23 renders over 4 h cut 60 s down to 36 s.

This module measures, it does not interpret. The source is decoded once into a
low-resolution grey signature track (SIG_FPS samples a second, letterbox bars
cropped), window by window in parallel and kept per window like the activity
track, so a long film finishes and a later call resumes. Each reference shot
(its own shot boundaries) gives a few sample frames; each is matched against
every source sample by normalised cross-correlation, sliding over the source
picture so a vertical crop, a zoom or a grade of the film still matches (the
correlation ignores brightness and contrast). The samples of one shot vote for
one source start; the result is a source range per reference shot, in the
reference's order and with its duration, and the measured score beside the
next-best place, so a weak match says so instead of pretending.
"""
import io
import math
import os
import subprocess
import time

import numpy as np

import activity

SIG_VERSION = 1
SIG_FPS = 2.0
SIG_W, SIG_H = 64, 36          # analysis raster of the source (grey)
SCALES = (1.0, 0.8, 0.64)      # the reference may be a zoom into the film
MIN_SHOT_S = 0.2
REF_SCENE_THRESHOLD = 18.0
BATCH = 1500                   # source samples per correlation mosaic


def _ffmpeg():
    return os.environ.get("FFMPEG_BIN") or "ffmpeg"


def _decode_grey(path, fps, w, h, start=None, length=None, budget_s=600.0,
                 cancel=None, fast=True):
    """uint8 frames [n, h, w] of a file window (no aspect kept)."""
    cmd = [_ffmpeg(), "-v", "error", "-nostdin", "-threads", "2"]
    if fast:
        # Analysis only: skipping the in-loop deblock filter decodes faster
        # and changes nothing a 64x36 grey raster can see.
        cmd += ["-skip_loop_filter", "all"]
    cmd += [*activity._span_args(start, length), "-i", path,
            "-map", "0:v:0", "-an", "-sn", "-dn",
            "-vf", f"fps={fps:g},scale={w}:{h}:flags=area,format=gray",
            "-f", "rawvideo", "pipe:1"]
    size = w * h
    out = []
    started = time.monotonic()
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.DEVNULL, bufsize=size * 64)
    try:
        while True:
            buf = proc.stdout.read(size)
            if not buf or len(buf) < size:
                break
            out.append(np.frombuffer(buf, dtype=np.uint8).reshape(h, w))
            if len(out) % 200 == 0:
                if cancel is not None and cancel.is_set():
                    raise TimeoutError("cancelled")
                if time.monotonic() - started > budget_s:
                    raise TimeoutError("signature pass over budget")
    finally:
        try:
            proc.kill()
        except Exception:  # noqa: BLE001
            pass
        proc.wait()
    if not out:
        return np.zeros((0, h, w), dtype=np.uint8)
    return np.stack(out)


def measure_window(path, fps=SIG_FPS, budget_s=600.0, cancel=None,
                   progress=None, start=None, length=None):
    """One window's signature: {"version", "fps", "t0", "frames": uint8 array}."""
    frames = _decode_grey(path, fps, SIG_W, SIG_H, start, length, budget_s,
                          cancel)
    return {"version": SIG_VERSION, "fps": float(fps),
            "t0": float(start or 0.0), "frames": frames,
            # measure_chunks drops a window with fewer than 2 "motion" rows
            "motion": [0.0] * int(frames.shape[0])}


def to_bytes(window):
    buf = io.BytesIO()
    np.savez_compressed(buf, frames=window["frames"],
                        meta=np.array([window["version"], window["fps"],
                                       window["t0"]], dtype=np.float64))
    return buf.getvalue()


def from_bytes(raw):
    with np.load(io.BytesIO(raw)) as z:
        version, fps, t0 = (float(v) for v in z["meta"])
        frames = z["frames"]
    return {"version": int(version), "fps": fps, "t0": t0, "frames": frames,
            "motion": [0.0] * int(frames.shape[0])}


def join(windows, indices, chunk_s=None):
    """(frames [n, h, w], times [n]) over windows ``indices`` in order."""
    chunk_s = chunk_s or activity.CHUNK_S
    frames, times = [], []
    for i in indices:
        w = windows[i]
        f = w["frames"]
        per = int(round(chunk_s * w["fps"]))
        f = f[:per]
        frames.append(f)
        times.append(i * chunk_s + np.arange(f.shape[0]) / w["fps"])
    if not frames:
        return np.zeros((0, SIG_H, SIG_W), np.uint8), np.zeros(0)
    return np.concatenate(frames), np.concatenate(times)


def content_box(frames, floor=14):
    """(y0, y1, x0, x1) of the picture inside black bars, measured over the
    whole stack (rows/columns whose mean over every sample stays dark)."""
    mean = frames.astype(np.float32).mean(axis=0)
    rows = np.where(mean.max(axis=1) > floor)[0]
    cols = np.where(mean.max(axis=0) > floor)[0]
    if rows.size < 4 or cols.size < 4:
        return 0, frames.shape[1], 0, frames.shape[2]
    return int(rows[0]), int(rows[-1]) + 1, int(cols[0]), int(cols[-1]) + 1


def reference_shots(path, duration):
    """[(start, end)] of the reference's own shots (the index's detector)."""
    import config
    try:
        from scenedetect import detect, ContentDetector
        # A missed cut merges two shots into one wrong range; an extra cut only
        # splits a shot into two neighbouring matches. The reference is cut
        # finer than the index cuts a source.
        found = detect(path, ContentDetector(
            threshold=min(config.SCENE_THRESHOLD, REF_SCENE_THRESHOLD),
            min_scene_len=4))
        shots = [(s.get_seconds(), e.get_seconds()) for s, e in found]
    except Exception:  # noqa: BLE001 - the whole clip as one shot
        shots = []
    shots = [(round(a, 3), round(b, 3)) for a, b in shots if b - a >= MIN_SHOT_S]
    if not shots:
        shots = [(0.0, round(float(duration), 3))]
    return shots


def _sample_offsets(dur, step=0.4, most=8):
    """Seconds into a shot to sample: one every ``step`` (at most ``most``,
    spread over the shot), one for a flash. Many samples agreeing on one
    source start is what separates a shot from a look-alike elsewhere."""
    if dur < 0.6:
        return [dur / 2]
    n = max(2, min(most, int(dur / step)))
    return [round(dur * (k + 0.5) / n, 3) for k in range(n)]


def _reference_frames(path, shots, width=192):
    """Grey frames of the reference at each shot's sample offsets, bars cropped
    (the raster is width x width*9/16 whatever the clip's aspect)."""
    times = []
    for k, (a, b) in enumerate(shots):
        for o in _sample_offsets(b - a):
            times.append((k, round(o, 3), a + o))
    if not times:
        return {}
    # one decode of the (short) reference at 10 samples a second
    out = {}
    h = int(round(width * 9 / 16))
    frames = _decode_grey(path, 10.0, width, h, fast=False,
                          budget_s=300.0)
    if frames.shape[0] == 0:
        return {}
    y0, y1, x0, x1 = content_box(frames)
    for k, o, t in times:
        i = min(frames.shape[0] - 1, max(0, int(round(t * 10.0))))
        out[(k, o)] = frames[i, y0:y1, x0:x1].astype(np.float32)
    return out


def _probe_duration(path):
    try:
        res = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration",
                              "-of", "csv=p=0", path], capture_output=True, text=True,
                             timeout=30)
        return float(res.stdout.strip())
    except Exception:  # noqa: BLE001
        return 0.0


def _probe_aspect(path):
    try:
        res = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=width,height:stream_side_data=rotation", "-of", "csv=p=0",
             path], capture_output=True, text=True, timeout=30)
        w, h = (int(v) for v in res.stdout.strip().split(",")[:2])
        return w / float(h)
    except Exception:  # noqa: BLE001
        return 16 / 9


def _templates(ref, raster_aspect, box_h, box_w):
    """The reference frame resized onto the source raster at each scale: its
    height a share of the source picture's height, its own aspect kept."""
    import cv2
    out = []
    for s in SCALES:
        th = max(6, int(round(box_h * s)))
        tw = max(6, int(round(th * raster_aspect)))
        if tw > box_w:
            tw = box_w
            th = max(6, int(round(tw / raster_aspect)))
        if th > box_h:
            continue
        t = cv2.resize(ref, (tw, th), interpolation=cv2.INTER_AREA)
        if float(t.std()) < 3.0:          # a flat frame (black, white) matches anything
            continue
        out.append((s, t))
    return out


def _edges(img):
    """Gradient magnitude: the picture's structure, which a grade leaves alone
    and which separates two smooth or similar-toned pictures."""
    import cv2
    a = img.astype(np.float32)
    gx = cv2.Sobel(a, cv2.CV_32F, 1, 0, ksize=3)
    gy = cv2.Sobel(a, cv2.CV_32F, 0, 1, ksize=3)
    return cv2.magnitude(gx, gy)


def _scores_one(frames, edge_frames, t):
    """Mean of the grey and the edge correlation (each the best placement)."""
    te = _edges(t)
    grey = _scores(frames, t)
    if float(te.std()) < 1.0:
        return grey
    return 0.5 * (grey + _scores(edge_frames, te))


def _scores_pair(frames, edge_frames, t):
    """The whole template, or its top and bottom bands together when that
    reads better: a fan edit's centred title covers the middle of the
    picture and leaves the bands above and below it as the film shot them."""
    whole = _scores_one(frames, edge_frames, t)
    h = t.shape[0]
    top, bottom = t[:int(h * 0.38)], t[h - int(h * 0.38):]
    if top.shape[0] < 6 or float(top.std()) < 3.0 or float(bottom.std()) < 3.0:
        return whole
    bands = 0.5 * (_scores_one(frames, edge_frames, top)
                   + _scores_one(frames, edge_frames, bottom))
    return np.maximum(whole, bands)


def _scores(frames, t):
    """Best normalised correlation of template ``t`` anywhere inside each
    source sample: [n] in -1..1."""
    import cv2
    n, h, w = frames.shape
    best = np.full(n, -1.0, dtype=np.float32)
    for t in [t]:
        th, tw = t.shape
        for a in range(0, n, BATCH):
            block = frames[a:a + BATCH]
            m = block.shape[0]
            mosaic = block.reshape(m * h, w)
            r = cv2.matchTemplate(mosaic, t, cv2.TM_CCOEFF_NORMED)
            rows = r.shape[0]
            pad = np.full((m * h - rows, r.shape[1]), -1.0, dtype=np.float32)
            r = np.vstack([r, pad]).reshape(m, h, r.shape[1])[:, :h - th + 1, :]
            got = np.nan_to_num(r.reshape(m, -1).max(axis=1), nan=-1.0)
            best[a:a + m] = np.maximum(best[a:a + m], got)
    return best


def match(frames, times, ref_frames, shots, ref_aspect, src_aspect=16 / 9,
          fps=SIG_FPS, window_s=0.5, apart_s=5.0, ref_raster=(192, 108)):
    """For each reference shot: {"ref": [a, b], "source": [s, e] or None,
    "score", "runner_up"}. frames are the source signature with bars still
    in; times their source seconds; ref_aspect / src_aspect the two files'
    display aspects (both rasters are squeezed to 16:9)."""
    # true width per raster pixel, relative to its height
    fs = float(src_aspect) / (SIG_W / float(SIG_H))
    fr = float(ref_aspect) / (ref_raster[0] / float(ref_raster[1]))
    y0, y1, x0, x1 = content_box(frames)
    src = frames[:, y0:y1, x0:x1].astype(np.float32)
    box_h, box_w = src.shape[1], src.shape[2]
    src_edges = np.stack([_edges(f) for f in src]) if src.shape[0] else src
    rows = []
    per_shot = {}
    for (k, o), ref in ref_frames.items():
        per_shot.setdefault(k, []).append((o, ref))
    for k, (a, b) in enumerate(shots):
        samples = per_shot.get(k) or []
        # one crop per shot: the samples of a shot vote at one scale together
        # (a zoom that changes inside the shot is followed by its neighbours'
        # agreement window, not by mixing scales, which lets a self-similar
        # picture match anywhere)
        by_scale = {}
        for o, ref in samples:
            true_aspect = ref.shape[1] / float(max(1, ref.shape[0])) * fr
            for sc, tpl in _templates(ref, true_aspect / fs, box_h, box_w):
                by_scale.setdefault(sc, []).append((o, _scores_pair(src, src_edges, tpl)))
        curves = max(by_scale.values(), key=len) if by_scale else []
        if not curves or src.shape[0] == 0:
            rows.append({"ref": [a, b], "source": None, "score": None,
                         "runner_up": None})
            continue
        # every sample votes for a source START: its curve moved back by its
        # offset into the shot; votes within window_s of each other agree
        n = src.shape[0]
        reach = max(1, int(round(window_s * fps)))
        total = None
        for sc, scurves in by_scale.items():
            if len(scurves) < len(curves):
                continue
            acc = np.zeros(n, dtype=np.float32)
            for o, c in scurves:
                shift = int(round(o * fps))
                moved = np.full(n, -1.0, dtype=np.float32)
                if shift < n:
                    moved[:n - shift] = c[shift:]
                # the best value within the agreement window around each start
                padded = np.pad(moved, (reach, reach), constant_values=-1.0)
                win = np.lib.stride_tricks.sliding_window_view(padded, 2 * reach + 1)
                acc += win.max(axis=1)
            acc /= len(scurves)
            total = acc if total is None else np.maximum(total, acc)
        i = int(np.argmax(total))
        score = float(total[i])
        far = np.abs(times - times[i]) > apart_s
        runner = float(total[far].max()) if far.any() else None
        start = float(times[i])
        rows.append({"ref": [round(a, 2), round(b, 2)],
                     "source": [round(start, 2), round(start + (b - a), 2)],
                     "score": round(score, 3),
                     "runner_up": None if runner is None else round(runner, 3)})
    return rows


def confident(row, floor=0.5, margin=0.05):
    """A measured match: high enough and clearly above the next-best place."""
    if not row.get("source") or row.get("score") is None:
        return False
    ru = row.get("runner_up")
    return row["score"] >= floor and (ru is None or row["score"] - ru >= margin)
