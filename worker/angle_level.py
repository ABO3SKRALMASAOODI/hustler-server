"""Level every camera angle (and every off-exposure stretch) to the hero look.

#2745 (p6664, p6665, a Plus payer): a 9 min recital filmed from two angles.
The index found 3 shots in the whole film, so nothing knew where the second
angle played; ``match_grade`` matched one hand-picked section with one LUT
and a global grade moved both angles together. The second angle stayed
brighter and greyer than the hero, and the dark stretch near 8:45 stayed dim.

This measures the picture itself instead of trusting the shot list:

  1. one ffmpeg pass samples the source (after the film's global grade, the
     picture the world-stage windows actually receive) every ``step``
     seconds at a small size;
  2. each sample becomes a look vector (Lab luma p10/p50/p90, chroma,
     a*, b*);
  3. samples group into looks (a camera angle, a lighting state) and the
     runs of one look become sections; a run shorter than ``MIN_RUN_S``
     joins its nearest neighbour;
  4. each section edge is refined on the native frames: a hard jump is a
     camera cut and the window lands on its first frame; a gradual change
     gets a ramp instead of a step;
  5. every look further than ``MIN_GAP`` from the hero gets a shot-match
     LUT fitted on its own samples against the hero's samples.

Pure measurement and segmentation live here (testable on arrays);
``tools_ext.finish_tools.level_angles`` writes the grade windows.
"""

import math
import subprocess

import numpy as np

SAMPLES_MAX = 240            # look samples over the window
STEP_MIN_S = 0.75
SAMPLE_W, SAMPLE_H = 128, 72
JOIN = 5.0                   # two samples closer than this share a look
MIN_GAP = 2.5                # a look this close to the hero is left alone
MIN_RUN_S = 2.0              # a shorter run is the neighbour's look
MAX_LOOKS = 8
BLACK_P90 = 12.0             # a look this dark (luma p90, Lab) is a fade
LUT_FRAMES = 14              # samples per look fed to the LUT fit
REFINE_W, REFINE_H = 48, 27
HARD_JUMP = 4.0              # frame-to-frame look jump that is a cut
SOFT_RAMP_S = 1.0


def look_vector(rgb):
    """(L10, L50, L90, chroma, a*, b*) of an RGB frame (H x W x 3 uint8)."""
    import lutlib
    px = np.asarray(rgb, float).reshape(-1, 3) / 255.0
    lab = lutlib.rgb_to_lab(px)
    L = lab[:, 0]
    c = np.hypot(lab[:, 1], lab[:, 2])
    return np.array([np.percentile(L, 10), np.percentile(L, 50),
                     np.percentile(L, 90), float(c.mean()),
                     float(lab[:, 1].mean()), float(lab[:, 2].mean())])


def look_distance(u, v):
    """Perceptual-ish distance of two look vectors (Lab units): the luma
    distribution, the greyness (chroma) and the cast."""
    d = np.asarray(u, float) - np.asarray(v, float)
    return float(math.sqrt((d[0] ** 2 + d[1] ** 2 + d[2] ** 2) / 3.0
                           + d[3] ** 2 + 0.5 * (d[4] ** 2 + d[5] ** 2)))


def group_looks(vecs, join=JOIN, max_looks=MAX_LOOKS):
    """Label each look vector with a look id (0..k-1): leader grouping in
    time order, then the closest looks merge while closer than ``join`` or
    while there are more than ``max_looks``."""
    vecs = [np.asarray(v, float) for v in vecs]
    cents, members, labels = [], [], []
    for i, v in enumerate(vecs):
        best, bd = None, None
        for k, c in enumerate(cents):
            d = look_distance(v, c)
            if bd is None or d < bd:
                best, bd = k, d
        if best is None or bd >= join:
            cents.append(v.copy())
            members.append([i])
            labels.append(len(cents) - 1)
        else:
            members[best].append(i)
            cents[best] = np.mean([vecs[j] for j in members[best]], axis=0)
            labels.append(best)
    while len(cents) > 1:
        pairs = [(look_distance(cents[a], cents[b]), a, b)
                 for a in range(len(cents)) for b in range(a + 1, len(cents))]
        d, a, b = min(pairs)
        if d >= join and len(cents) <= max_looks:
            break
        members[a] += members[b]
        cents[a] = np.mean([vecs[j] for j in members[a]], axis=0)
        del cents[b], members[b]
        labels = [a if x == b else (x - 1 if x > b else x) for x in labels]
    return labels, cents


def runs_of(labels, times, step, vecs, min_run_s=MIN_RUN_S):
    """[(look, first sample, last sample)] runs; a run shorter than
    ``min_run_s`` takes the look of its nearer neighbour (by look vector)."""
    labels = list(labels)
    changed = True
    while changed:
        changed = False
        runs = _runs(labels)
        if len(runs) < 2:
            break
        for r, (k, i, j) in enumerate(runs):
            if (j - i + 1) * step >= min_run_s:
                continue
            mean = np.mean([vecs[x] for x in range(i, j + 1)], axis=0)
            opts = []
            if r > 0:
                opts.append(runs[r - 1][0])
            if r + 1 < len(runs):
                opts.append(runs[r + 1][0])
            cent = {o: np.mean([vecs[x] for x in range(len(labels))
                                if labels[x] == o], axis=0) for o in opts}
            to = min(opts, key=lambda o: look_distance(mean, cent[o]))
            for x in range(i, j + 1):
                labels[x] = to
            changed = True
            break
    return _runs(labels)


def _runs(labels):
    out = []
    for i, k in enumerate(labels):
        if out and out[-1][0] == k:
            out[-1][2] = i
        else:
            out.append([k, i, i])
    return [tuple(r) for r in out]


def edge_from_diffs(times, vecs):
    """(edge time, hard) from native-frame look vectors around an edge: the
    largest frame-to-frame jump; hard when it stands out as a cut."""
    if len(vecs) < 3:
        return None, False
    d = [look_distance(vecs[i], vecs[i + 1]) for i in range(len(vecs) - 1)]
    k = int(np.argmax(d))
    med = float(np.median(d)) if d else 0.0
    hard = d[k] >= HARD_JUMP and d[k] >= 3.0 * max(med, 0.3)
    return float(times[k + 1]), bool(hard)


# ── ffmpeg sampling ─────────────────────────────────────────────────────

def _ffmpeg_raw(cmd, w, h, timeout):
    p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                       timeout=timeout)
    if p.returncode != 0:
        raise RuntimeError((p.stderr or b"")[-400:].decode("utf8", "replace"))
    n = len(p.stdout) // (w * h * 3)
    return np.frombuffer(p.stdout[:n * w * h * 3], np.uint8).reshape(
        n, h, w, 3)


def sample(path, t0, t1, step, chain=None, w=SAMPLE_W, h=SAMPLE_H,
           timeout=900):
    """(times, frames) every ``step`` s of source [t0, t1), graded by
    ``chain`` (the film's global grade) when given; one decode pass."""
    vf = f"fps=1/{step:.4f}:start_time={t0:.3f},scale={w}:{h}:flags=area"
    if chain:
        vf += "," + chain
    vf += ",format=rgb24"
    base = ["ffmpeg", "-nostdin", "-v", "error", "-threads", "2",
            "-ss", f"{t0:.3f}", "-t", f"{max(0.05, t1 - t0):.3f}",
            "-i", path, "-map", "0:v:0", "-an", "-sn", "-dn"]
    tail = ["-f", "rawvideo", "-pix_fmt", "rgb24", "-"]
    try:
        frames = _ffmpeg_raw(base + ["-vf", vf] + tail, w, h, timeout)
    except RuntimeError:
        if not chain:
            raise
        frames = _ffmpeg_raw(base + ["-vf", vf.replace("," + chain, "")]
                             + tail, w, h, timeout)
    times = [t0 + (k + 0.5) * step for k in range(len(frames))]
    return times, frames


_FPS = {}


def file_fps(path):
    """The video stream's frame rate (ffprobe), or None."""
    if path in _FPS:
        return _FPS[path]
    fps = None
    try:
        p = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0",
             "-show_entries", "stream=avg_frame_rate,r_frame_rate",
             "-of", "default=nw=1:nk=1", path],
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, timeout=30)
        for line in p.stdout.decode().split():
            n, _s, d = line.partition("/")
            v = float(n) / float(d or 1)
            if 1.0 <= v <= 240.0:
                fps = v
                break
    except Exception:  # noqa: BLE001
        fps = None
    _FPS[path] = fps
    return fps


def refine_edge(path, t_a, t_b, chain=None, timeout=120):
    """(edge time, hard) of the look change between source t_a and t_b,
    measured on every native frame; (midpoint, False) when unreadable."""
    mid = 0.5 * (t_a + t_b)
    try:
        vf = f"scale={REFINE_W}:{REFINE_H}:flags=area"
        if chain:
            vf += "," + chain
        vf += ",format=rgb24"
        frames = _ffmpeg_raw(
            ["ffmpeg", "-nostdin", "-v", "error", "-threads", "1",
             "-ss", f"{t_a:.3f}", "-t", f"{max(0.1, t_b - t_a):.3f}",
             "-i", path, "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf,
             "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
            REFINE_W, REFINE_H, timeout)
    except Exception:  # noqa: BLE001 — the coarse edge still levels
        return mid, False
    if len(frames) < 3:
        return mid, False
    # an accurate input seek starts on the first frame at or after t_a
    fps = file_fps(path)
    if fps:
        f0 = math.ceil(t_a * fps - 1e-3)
        times = [(f0 + k) / fps for k in range(len(frames))]
    else:
        dt = (t_b - t_a) / float(len(frames))
        times = [t_a + k * dt for k in range(len(frames))]
    t, hard = edge_from_diffs(times, [look_vector(f) for f in frames])
    if t is None:
        return mid, False
    return t, hard


def mix_features(frame, gx=4, gy=3):
    """Region mean colours of one frame: linear in a crossfade's mix (the
    mean of a blend is the blend of the means), unlike Lab quantiles."""
    f = np.asarray(frame, float)
    h, w = f.shape[:2]
    out = []
    for r in range(gy):
        for c in range(gx):
            out.append(f[r * h // gy:(r + 1) * h // gy,
                         c * w // gx:(c + 1) * w // gx].reshape(-1, 3)
                       .mean(axis=0))
    return np.concatenate(out)


def transition_span(times, feats, t_edge):
    """(first, last) time of a gradual look change around ``t_edge``.

    ``feats`` are features linear in a crossfade (``mix_features``): each
    frame's mix is its projection between the outgoing and incoming ends,
    fitted with flat - linear ramp - flat (least squares), so the footage's
    own motion before and after does not shift the span. A dissolve is
    levelled ACROSS these frames, so its strength follows the mix (#2745,
    q1208 req3: a 1 s ramp placed after the dissolve's middle let the
    brighter angle play un-levelled, a +9..13 luma flash at every angle
    change)."""
    n = len(feats)
    if n < 4:
        return t_edge, t_edge
    F = np.asarray(feats, float).reshape(n, -1)
    m = max(1, min(3, n // 4))
    fa, fb = F[:m].mean(axis=0), F[-m:].mean(axis=0)
    d = fb - fa
    den = float(d @ d)
    if den < 1e-9:
        return t_edge, t_edge
    prog = np.clip((F - fa) @ d / den, -0.5, 1.5)
    x = np.arange(n, dtype=float)
    best, span = None, (0, n - 1)
    for i in range(n - 1):
        js = np.arange(i + 1, n)
        mdl = np.clip((x[None, :] - i) / (js[:, None] - i), 0.0, 1.0)
        sse = ((mdl - prog[None, :]) ** 2).sum(axis=1)
        k = int(np.argmin(sse))
        if best is None or sse[k] < best:
            best, span = float(sse[k]), (i, int(js[k]))
    i, j = span
    return float(times[i]), float(times[j])


def refine_transition(path, t_a, t_b, chain=None, timeout=120):
    """(edge time, hard, (first, last)) of the look change between source
    t_a and t_b: ``refine_edge`` plus the span a gradual change covers."""
    mid = 0.5 * (t_a + t_b)
    try:
        times, frames = _native(path, t_a, t_b, chain, timeout)
    except Exception:  # noqa: BLE001 — the coarse edge still levels
        return mid, False, (mid, mid)
    if len(frames) < 3:
        return mid, False, (mid, mid)
    vecs = [look_vector(f) for f in frames]
    t, hard = edge_from_diffs(times, vecs)
    if t is None:
        return mid, False, (mid, mid)
    if hard:
        return t, True, (t, t)
    return t, False, transition_span(times, [mix_features(f) for f in frames],
                                     t)


def _native(path, t_a, t_b, chain, timeout):
    vf = f"scale={REFINE_W}:{REFINE_H}:flags=area"
    if chain:
        vf += "," + chain
    vf += ",format=rgb24"
    frames = _ffmpeg_raw(
        ["ffmpeg", "-nostdin", "-v", "error", "-threads", "1",
         "-ss", f"{t_a:.3f}", "-t", f"{max(0.1, t_b - t_a):.3f}",
         "-i", path, "-map", "0:v:0", "-an", "-sn", "-dn", "-vf", vf,
         "-f", "rawvideo", "-pix_fmt", "rgb24", "-"],
        REFINE_W, REFINE_H, timeout)
    fps = file_fps(path)
    if fps:
        f0 = math.ceil(t_a * fps - 1e-3)
        times = [(f0 + k) / fps for k in range(len(frames))]
    else:
        dt = (t_b - t_a) / float(max(1, len(frames)))
        times = [t_a + k * dt for k in range(len(frames))]
    return times, frames


# ── the levelling cube ──────────────────────────────────────────────────

LEVEL_Q = np.linspace(1.0, 99.0, 25)
LUMA_SHIFT_MAX = 28.0        # Lab L units any quantile may move
CHROMA_K = (0.6, 1.8)        # chroma scale limits
CAST_MAX = 12.0              # a*/b* shift limit


BLACK_HOLD_Q = (5.0, 25.0)    # quantiles where a lift fades in (#2745)
BLACK_HOLD_L = (4.0, 20.0)    # Lab L where a lift fades in
TIE_L = 0.5                   # quantiles closer than this (Lab L) are one
END_L = (6.0, 18.0, 92.0, 99.0)  # Lab L where the colour move fades in/out


def _smooth(x):
    x = np.clip(np.asarray(x, float), 0.0, 1.0)
    return x * x * (3.0 - 2.0 * x)


def end_weight(L):
    """1 in the body of the tone range, 0 at black and white (Lab L)."""
    a, b, c, e = END_L
    L = np.asarray(L, float)
    return _smooth((L - a) / (b - a)) * (1.0 - _smooth((L - c) / (e - c)))


def level_params(src_rgb, ref_rgb):
    """(src L quantiles, mapped L quantiles, chroma scale, (da, db)): the
    measured move from ``src_rgb``'s look to ``ref_rgb``'s."""
    import lutlib
    ls = lutlib.rgb_to_lab(np.asarray(src_rgb, float).reshape(-1, 3) / 255.0)
    lr = lutlib.rgb_to_lab(np.asarray(ref_rgb, float).reshape(-1, 3) / 255.0)
    qs = np.percentile(ls[:, 0], LEVEL_Q)
    qr = np.percentile(lr[:, 0], LEVEL_Q)
    d = np.clip(qr - qs, -LUMA_SHIFT_MAX, LUMA_SHIFT_MAX)
    # #2745 (q1208 req3): the dark end was mapped onto the hero's too, so
    # a greyer hero lifted every black of the levelled angle (darkest tenth
    # 37-48 against 18). The darks may deepen toward the hero but are
    # never lifted: no lift at or below p5, full move from p25.
    # ... and by the value itself: a deep shadow (L under 4) is never lifted
    # whatever share of the frame it is, full move from L 20
    wq = _smooth((LEVEL_Q - BLACK_HOLD_Q[0])
                 / (BLACK_HOLD_Q[1] - BLACK_HOLD_Q[0]))
    wl = _smooth((qs - BLACK_HOLD_L[0]) / (BLACK_HOLD_L[1] - BLACK_HOLD_L[0]))
    d = np.where(d > 0, d * np.minimum(wq, wl), d)
    qr = qs + d
    # a value many quantiles share (a black floor holding a fifth of the
    # frame: p1..p21 all at L 0) maps where its LOWEST quantile maps; the
    # tied upper ones handed near-black pixels the p21 lift (proof, 9 Dec)
    keep = np.ones(len(qs), bool)
    for i in range(1, len(qs)):
        if qs[i] - qs[np.flatnonzero(keep[:i])[-1]] < TIE_L:
            keep[i] = False
    qs, qr = qs[keep], qr[keep]
    qs = np.maximum.accumulate(qs + np.arange(len(qs)) * 1e-6)
    qr = np.maximum.accumulate(qr)
    cs = float(np.hypot(ls[:, 1], ls[:, 2]).mean())
    cr = float(np.hypot(lr[:, 1], lr[:, 2]).mean())
    k = float(np.clip(cr / max(cs, 1e-3), *CHROMA_K))
    da = float(np.clip(lr[:, 1].mean() - k * ls[:, 1].mean(),
                       -CAST_MAX, CAST_MAX))
    db = float(np.clip(lr[:, 2].mean() - k * ls[:, 2].mean(),
                       -CAST_MAX, CAST_MAX))
    return qs, qr, k, (da, db)


def level_lut(src_rgb, ref_rgb, size=33):
    """A cube that levels ``src_rgb``'s look to ``ref_rgb``'s: luma by
    quantile mapping (a monotone tone curve, black and white anchored),
    chroma by the measured scale, the cast by the measured shift."""
    import lutlib
    qs, qr, k, (da, db) = level_params(src_rgb, ref_rgb)
    xs = np.concatenate([[0.0], qs, [100.0]])
    ys = np.concatenate([[0.0], qr, [100.0]])
    ys = np.maximum.accumulate(np.clip(ys, 0.0, 100.0))
    grid = lutlib.identity(size).table.astype(np.float64)
    lab = lutlib.rgb_to_lab(grid.reshape(-1, 3)).reshape(grid.shape)
    out = lab.copy()
    out[..., 0] = np.interp(lab[..., 0], xs, ys)
    # the colour move fades out at black and white: a cast or a chroma
    # gain on L 0 / L 100 tints the black floor and the paper white
    w = end_weight(lab[..., 0])
    kk = 1.0 + (k - 1.0) * w
    out[..., 1] = lab[..., 1] * kk + da * w
    out[..., 2] = lab[..., 2] * kk + db * w
    rgb = np.clip(lutlib.lab_to_rgb(out.reshape(-1, 3)), 0.0, 1.0)
    return lutlib.Lut(rgb.reshape(grid.shape).astype(np.float32),
                      title="level")
