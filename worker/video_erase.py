"""Remove a moving object from moving footage: fill each frame from its ALIGNED neighbours.

#2069 / #77 (p6967, 29 Dec 2026): "remove the little boy in the center". The
clip is one 43.8 s handheld shot of a dance class: the camera pans and the
boy dances across the floor. The erase stored one still rectangle for the
whole clip and filled it from its own surroundings, so it smeared a grey
column and the boy walked out of it. The 19 Dec follow (#3356) moved the box
with the object but still filled it from the SAME pixels of earlier frames,
which only works when the camera is still.

Here the hole on frame t (the object's tracked box) is filled from frames
before AND after t, each warped onto t by the homography of the background
between them (features outside the holes, RANSAC; the camera's own motion).
A neighbour fills only pixels where its own copy of the object is not, and
only when the ring around the hole matches after warping (the alignment
held). Its colour is matched to t on that ring. What no neighbour can show
(the object never moved off it) is repainted from its surroundings by the
ordinary repaint. All signal processing; the vision model only said WHERE
the object is (object_locate).
"""

import math
import subprocess

import numpy as np

import http_inputs
import config
import media

ALIGN_WIDTH = 480            # homographies are measured at this width
FILL_WIDTH = 960             # neighbours are held at this width (memory does not grow with 4K)
REACH_S = 8.0                # furthest neighbour, seconds each way
STRIDE = 6                   # neighbours are every STRIDE-th frame
MAX_CANDIDATES = 22          # neighbours aligned per frame (all of _offsets at 30 fps)
MIN_VALUES = 1               # values a pixel needs from neighbours to be filled
RING_PX = 18                 # ring around the hole that checks alignment
RING_MAX = 30.0              # median |diff| (0-255) on the ring for a usable neighbour
MIN_INLIERS = 24
FEATHER_PX = 4


def _offsets(reach, stride=STRIDE):
    """Neighbour distances in frames, spread from near to far, both directions
    (nearest first): a far neighbour is where a slow object has moved off."""
    ds, d = [], stride
    while d <= reach:
        ds.append(d)
        d = max(d + stride, int(round(d * 1.4 / stride)) * stride)
    out = []
    for d in ds:
        out.extend((d, -d))
    return out


def _gray(frame, scale):
    import cv2
    g = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    if scale == 1.0:
        return g
    return cv2.resize(g, None, fx=scale, fy=scale, interpolation=cv2.INTER_AREA)


def _features(g_t, boxes, a, grow=6):
    """Corner points of frame t (align scale) outside every hole."""
    import cv2
    m = np.full(g_t.shape, 255, np.uint8)
    for b in boxes:
        x0, y0, x1, y1 = (int(round(v * a)) for v in b)
        m[max(0, y0 - grow):max(0, y1 + grow), max(0, x0 - grow):max(0, x1 + grow)] = 0
    pts = cv2.goodFeaturesToTrack(g_t, maxCorners=300, qualityLevel=0.01, minDistance=7, mask=m)
    return pts if pts is not None and len(pts) >= MIN_INLIERS else None


def homography(pts, g_t, g_j):
    """3x3 map from frame t's align-scale pixels to frame j's, or None."""
    import cv2
    nxt, st, _err = cv2.calcOpticalFlowPyrLK(g_t, g_j, pts, None, winSize=(21, 21), maxLevel=4)
    if nxt is None:
        return None
    ok = st.reshape(-1) == 1
    if ok.sum() < MIN_INLIERS:
        return None
    Hs, inl = cv2.findHomography(pts.reshape(-1, 2)[ok], nxt.reshape(-1, 2)[ok], cv2.RANSAC, 2.0)
    if Hs is None or inl is None or int(inl.sum()) < MIN_INLIERS:
        return None
    return Hs


class _Hole:
    """One frame's hole: the union bbox with a margin (band) and its mask."""

    def __init__(self, boxes, W, H, margin):
        x0 = max(0, int(min(b[0] for b in boxes)) - margin)
        y0 = max(0, int(min(b[1] for b in boxes)) - margin)
        x1 = min(W, int(math.ceil(max(b[2] for b in boxes))) + margin)
        y1 = min(H, int(math.ceil(max(b[3] for b in boxes))) + margin)
        self.x0, self.y0, self.x1, self.y1 = x0, y0, x1, y1
        m = np.zeros((y1 - y0, x1 - x0), np.uint8)
        for b in boxes:
            bx0, by0 = int(round(b[0])) - x0, int(round(b[1])) - y0
            bx1, by1 = int(round(b[2])) - x0, int(round(b[3])) - y0
            m[max(0, by0):max(0, by1), max(0, bx0):max(0, bx1)] = 255
        self.mask = m > 0


def fill_frame(frame, boxes, neighbours, g_t, a, f, own_boxes_of):
    """Fill the union of ``boxes`` (full-res pixel boxes) on ``frame`` from
    ``neighbours`` [(fill-res frame_j, align gray_j, key)] warped onto it.

    Each hole pixel takes the MEDIAN of the neighbours that show it with the
    object off it, so a dancer crossing behind in one neighbour does not
    ghost in. Returns (band float, filled mask, todo mask, hole, used)."""
    import cv2
    H, W = frame.shape[:2]
    hole = _Hole(boxes, W, H, RING_PX + FEATHER_PX)
    bh, bw = hole.mask.shape
    band = frame[hole.y0:hole.y1, hole.x0:hole.x1].astype(np.float32)
    k = 2 * RING_PX + 1
    near = cv2.dilate(hole.mask.astype(np.uint8), np.ones((k, k), np.uint8)) > 0
    ring = near & ~hole.mask
    pts = _features(g_t, boxes, a)
    out = band.copy()
    if pts is None:
        return out, np.zeros_like(hole.mask), hole.mask.copy(), hole, 0
    T = np.array([[1.0, 0, hole.x0], [0, 1.0, hole.y0], [0, 0, 1.0]])
    A = np.diag([a, a, 1.0])
    F = np.diag([f / a, f / a, 1.0])
    hy, hx = np.nonzero(hole.mask)
    vals, oks = [], []
    used = tried = 0
    for fj, gj, key in neighbours:
        if tried >= MAX_CANDIDATES:
            break
        tried += 1
        Hs = homography(pts, g_t, gj)
        if Hs is None:
            continue
        M = F @ Hs @ A @ T                       # band pixel -> fill-res pixel of j
        warped = cv2.warpPerspective(fj, M, (bw, bh), flags=cv2.INTER_LINEAR | cv2.WARP_INVERSE_MAP,
                                     borderMode=cv2.BORDER_CONSTANT, borderValue=0)
        hj, wj = fj.shape[:2]
        valid_src = np.full((hj, wj), 255, np.uint8)
        for b in own_boxes_of(key):
            x0, y0, x1, y1 = (int(round(v * f)) for v in b)
            valid_src[max(0, y0 - 4):max(0, y1 + 4), max(0, x0 - 4):max(0, x1 + 4)] = 0
        valid = cv2.warpPerspective(valid_src, M, (bw, bh),
                                    flags=cv2.INTER_NEAREST | cv2.WARP_INVERSE_MAP,
                                    borderMode=cv2.BORDER_CONSTANT, borderValue=0) > 0
        rv = ring & valid
        if rv.sum() < 40:
            continue
        wf = warped.astype(np.float32)
        d = wf[rv] - band[rv]
        if float(np.median(np.abs(d))) > RING_MAX:
            continue
        gain = np.median(d, axis=0)              # per-channel colour match on the ring
        ok = valid[hy, hx]
        if not ok.any():
            continue
        vals.append(wf[hy, hx] - gain)
        oks.append(ok)
        used += 1
    todo = hole.mask.copy()
    if vals:
        V = np.stack(vals)                       # n x P x 3
        O = np.stack(oks)                        # n x P
        cnt = O.sum(axis=0)
        Vn = np.where(O[..., None], V, np.nan)
        import warnings
        with np.errstate(all="ignore"), warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            med = np.nanmedian(Vn, axis=0)       # P x 3, per channel
        have = cnt >= MIN_VALUES
        out[hy[have], hx[have]] = med[have]
        todo[hy[have], hx[have]] = False
    filled = hole.mask & ~todo
    return out, filled, todo, hole, used


def _composite(frame, hole, out_band):
    import cv2
    m = hole.mask.astype(np.float32)
    k = 2 * FEATHER_PX + 1
    al = cv2.GaussianBlur(cv2.dilate(m, np.ones((3, 3), np.uint8)), (k, k), 0)
    al = np.maximum(al, m)[..., None]
    band = frame[hole.y0:hole.y1, hole.x0:hole.x1].astype(np.float32)
    mixed = band * (1.0 - al) + out_band * al
    frame[hole.y0:hole.y1, hole.x0:hole.x1] = np.clip(mixed, 0, 255).astype(np.uint8)


def _repaint_rest(hole, out_band, todo, regs, repaint_fn):
    """Repaint the pixels no neighbour could show, from their surroundings
    (the ordinary repaint, which reads the already filled pixels around them)."""
    import cv2
    if not todo.any():
        return out_band
    band = np.clip(out_band, 0, 255).astype(np.uint8)
    m = todo.astype(np.uint8) * 255
    rep = None
    if repaint_fn is not None and regs:
        r = regs[0]
        r.plate = r.plate_ok = None
        r.static_fill_mask = None
        try:
            rep = repaint_fn(band, m, r)
        except Exception:  # noqa: BLE001 - TELEA is the floor
            rep = None
    if rep is None:
        rep = cv2.inpaint(band, m, 5, cv2.INPAINT_TELEA)
    return rep.astype(np.float32)


def _decoder(src, ds, de, fps, vf_tail, W, H):
    return subprocess.Popen(http_inputs.resilient(
        ["ffmpeg", "-v", "error", "-ss", f"{ds:.6f}", "-i", src, "-t", f"{de - ds:.6f}",
         "-vf", f"fps={fps:.5f},{vf_tail}", "-fps_mode", "passthrough",
         # passthrough: a select= tail must not be re-filled to the input rate
         # (the muxer duplicated each kept frame, so neighbour k was frame k/6)
         "-pix_fmt", "bgr24", "-f", "rawvideo", "pipe:1"]), stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
        bufsize=min(W * H * 3 * 4, 8 << 20))


def build_tracked_patch(src, regs, ps, pe, W, H, fps, out_path, *, crf=23, preset="veryfast",
                        progress_cb=None, repaint_fn=None):
    """inpaint.build_patch for regions that follow a moving object (``track``):
    a whole-frame patch clip of [ps, pe].

    Two decoders read the same frames: one streams every frame at full size
    for the output, the other runs ahead and keeps every STRIDE-th frame at
    FILL_WIDTH as neighbours, REACH_S each way."""
    info = media.probe(src)
    dur = float(info["duration"])
    reach = max(STRIDE, int(round(REACH_S * fps / STRIDE)) * STRIDE)
    offsets = _offsets(reach)
    pre = min(ps, reach / fps)
    post = min(max(0.0, dur - pe), reach / fps)
    ds, de = ps - pre, pe + post
    first_out = int(round(pre * fps))
    n_out = max(1, int(round((pe - ps) * fps)))
    f = min(1.0, FILL_WIDTH / float(W))
    a = min(1.0, ALIGN_WIDTH / float(W))
    fw, fh = max(2, int(round(W * f / 2)) * 2), max(2, int(round(H * f / 2)) * 2)
    f = fw / float(W)
    tracked = [r for r in regs if r.track]
    still = [r for r in regs if not r.track]
    if still:
        import inpaint
        for r in still:
            inpaint._build_plate(src, r, W, H, dur)

    def boxes_at(idx):
        """Holes to fill on output frame idx (the region's own window)."""
        t = ds + idx / fps
        return [r.box_at(t) for r in tracked if r.active(t)]

    def object_at(idx):
        """Where the object IS on neighbour frame idx, wherever its track
        reaches, inside the patch window or not: a neighbour past the window
        still shows it there, and its pixels must never fill a hole."""
        t = ds + idx / fps
        return [r.box_at(t) for r in tracked
                if r.track[0][0] - 0.25 <= t <= r.track[-1][0] + 0.25]

    main = _decoder(src, ds, de, fps, f"scale={W}:{H}", W, H)
    side = _decoder(src, ds, de, fps, f"select=not(mod(n\\,{STRIDE})),scale={fw}:{fh}", fw, fh)
    x264p = f"rc-lookahead={config.CLEAN_X264_LOOKAHEAD}:sync-lookahead=0"
    enc = subprocess.Popen(
        ["ffmpeg", "-y", "-v", "error", "-f", "rawvideo", "-pix_fmt", "bgr24",
         "-s", f"{W}x{H}", "-r", f"{fps:.5f}", "-i", "pipe:0", "-c:v", "libx264",
         "-preset", preset, "-crf", str(crf), "-threads", str(config.CLEAN_X264_THREADS),
         "-x264-params", x264p, "-pix_fmt", "yuv420p", "-movflags", "+faststart", out_path],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    side_bytes, main_bytes = fw * fh * 3, W * H * 3
    near = {}                   # idx (multiple of STRIDE) -> (fill frame, align gray)
    side_next = 0
    side_eof = False
    written = touched = 0
    hole_px = aligned_px = 0
    a_side = a / f

    def pull_side():
        nonlocal side_next, side_eof
        raw = side.stdout.read(side_bytes)
        if not raw or len(raw) < side_bytes:
            side_eof = True
            return
        fr = np.frombuffer(raw, np.uint8).reshape(fh, fw, 3)
        near[side_next] = (fr, _gray(fr, a_side))
        side_next += STRIDE

    try:
        cur = 0
        while written < n_out:
            raw = main.stdout.read(main_bytes)
            if not raw or len(raw) < main_bytes:
                break
            if cur < first_out:
                cur += 1
                continue
            while not side_eof and side_next <= cur + reach:
                pull_side()
            for k in [k for k in near if k < cur - reach]:
                del near[k]
            fr = np.frombuffer(raw, np.uint8).reshape(H, W, 3)
            frame = fr
            boxes = boxes_at(cur)
            if boxes:
                neigh = []
                base = cur // STRIDE * STRIDE
                for o in offsets:
                    j = base + o
                    if j in near and abs(j - cur) >= STRIDE // 2:
                        neigh.append((near[j][0], near[j][1], j))
                frame = fr.copy()
                if f < 0.999:
                    # A large source (the export's original): the hole is filled
                    # at FILL_WIDTH, where the neighbours are held, and set into
                    # the full frame upscaled. The cost no longer grows with 4K.
                    import cv2
                    small = cv2.resize(fr, (fw, fh), interpolation=cv2.INTER_AREA)
                    sb = [tuple(v * f for v in b) for b in boxes]
                    out_band, filled, todo, hole, _used = fill_frame(
                        small, sb, neigh, _gray(small, a / f), a / f, 1.0,
                        lambda k: [tuple(v * f for v in b) for b in object_at(k)])
                    out_band = _repaint_rest(hole, out_band, todo, tracked, repaint_fn)
                    _composite(small, hole, out_band)
                    big = _Hole(boxes, W, H, RING_PX + FEATHER_PX)
                    up = cv2.resize(small, (W, H), interpolation=cv2.INTER_LINEAR)
                    _composite(frame, big, up[big.y0:big.y1, big.x0:big.x1].astype(np.float32))
                else:
                    out_band, filled, todo, hole, _used = fill_frame(
                        fr, boxes, neigh, _gray(fr, a), a, f, object_at)
                    out_band = _repaint_rest(hole, out_band, todo, tracked, repaint_fn)
                    _composite(frame, hole, out_band)
                hole_px += int(hole.mask.sum())
                aligned_px += int(filled.sum())
                touched += 1
            if still:
                t = ds + cur / fps
                if frame is fr:
                    frame = fr.copy()
                for r in still:
                    if r.active(t):
                        b = r.crop(frame)
                        m = r.repaint_mask(b)
                        if m.any() and repaint_fn is not None:
                            frame[r.y0:r.y1, r.x0:r.x1] = repaint_fn(b, m, r)
            enc.stdin.write(np.ascontiguousarray(frame).tobytes())
            written += 1
            if progress_cb and written % 30 == 0:
                progress_cb(min(0.99, written / float(n_out)))
            cur += 1
    finally:
        try:
            enc.stdin.close()
        except Exception:
            pass
        for d in (main, side):
            try:
                d.stdout.close()
                d.kill()
                d.wait(timeout=30)
            except Exception:
                pass
        err = enc.stderr.read().decode("utf-8", "replace")[-800:]
        rc = enc.wait(timeout=config.FFMPEG_TIMEOUT_S)
    if rc != 0 or written == 0:
        raise media.MediaError(f"patch encode failed: {err or 'no frames'}")
    share = round(100.0 * aligned_px / hole_px, 1) if hole_px else 0.0
    return {"frames": written, "frames_touched": touched, "width": W, "height": H,
            "crop": None, "fps": round(fps, 3), "src_start": round(ps, 3),
            "src_end": round(ps + written / fps, 3), "aligned_fill_pct": share,
            "plates": [{"static": False, "plate": False, "fill": "box", "escalated": False,
                        "moving": bool(r.track)} for r in regs]}
