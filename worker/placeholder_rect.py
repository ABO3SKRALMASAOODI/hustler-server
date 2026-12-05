"""Measure a designed placeholder card on the program picture (#2331).

p6535: a trailer whose cards read "CLIP PENDIENTE"; the ask was real gameplay
inside each card. add_overlay could only cover the whole frame, and nothing
could say where a card was. This finds the card from the pixels: a large flat
rectangle (low local detail, near-uniform colour, a printed label inside it
allowed) at a program second, and the span it stays on screen.

Signal processing only: local standard deviation, connected components,
bounding-box fill. No model, no words.
"""

import numpy as np

FLAT_STD = 6.0          # 8-bit grey levels of local std that read as flat
MIN_AREA = 0.02         # of the frame
MAX_AREA = 0.80
MIN_FILL = 0.80         # component pixels / its bounding box (a rectangle)
SPAN_STEP = 0.25
SPAN_MAX_S = 8.0
SAME_BOX = 10.0         # mean abs grey difference that still reads as the card


def _grey(rgb):
    a = np.asarray(rgb, np.float32)
    return a[..., 0] * 0.299 + a[..., 1] * 0.587 + a[..., 2] * 0.114


def find_cards(rgb):
    """[(x0, y0, x1, y1) fractions, area] of flat rectangles in a frame,
    largest first."""
    import cv2
    g = _grey(rgb)
    H, W = g.shape
    k = max(5, int(round(min(H, W) / 60)) | 1)
    mean = cv2.blur(g, (k, k))
    sq = cv2.blur(g * g, (k, k))
    std = np.sqrt(np.maximum(sq - mean * mean, 0))
    flat = (std < FLAT_STD).astype(np.uint8)
    # the printed label inside a card is a hole: close it
    close = max(9, int(round(min(H, W) / 12)) | 1)
    flat = cv2.morphologyEx(flat, cv2.MORPH_CLOSE,
                            np.ones((close, close), np.uint8))
    n, lab, stats, _c = cv2.connectedComponentsWithStats(flat, 8)
    out = []
    for i in range(1, n):
        x, y, w, h, area = stats[i]
        if w >= W - 2 and h >= H - 2:
            continue                      # the whole frame is flat: no card
        frac = (w * h) / float(W * H)
        if not MIN_AREA <= frac <= MAX_AREA:
            continue
        if area / float(w * h) < MIN_FILL:
            continue
        out.append(((x / W, y / H, (x + w) / W, (y + h) / H), frac))
    out.sort(key=lambda r: -r[1])
    return out


def card_at(frame_at, t, prog):
    """{box: [x0,y0,x1,y1], start, end} of the largest card at program second
    ``t`` and the span it stays (same pixels in the box), or None.
    ``frame_at(t)`` returns an RGB array of the program at t, or None."""
    f = frame_at(t)
    if f is None:
        return None
    cards = find_cards(f)
    if not cards:
        return None
    box = cards[0][0]
    H, W = f.shape[:2]
    x0, y0, x1, y1 = (int(box[0] * W), int(box[1] * H), int(box[2] * W),
                      int(box[3] * H))
    ref = _grey(f)[y0:y1, x0:x1]

    def same(tt):
        g = frame_at(tt)
        if g is None or g.shape[:2] != f.shape[:2]:
            return False
        return float(np.mean(np.abs(_grey(g)[y0:y1, x0:x1] - ref))) < SAME_BOX
    a = t
    while a - SPAN_STEP >= 0 and t - a < SPAN_MAX_S and same(a - SPAN_STEP):
        a -= SPAN_STEP
    b = t
    while b + SPAN_STEP <= prog and b - t < SPAN_MAX_S and same(b + SPAN_STEP):
        b += SPAN_STEP
    return {"box": [round(v, 4) for v in box], "start": round(a, 2),
            "end": round(min(prog, b + SPAN_STEP / 2), 2)}


def cover_crop(asset_aspect, box_aspect):
    """source_crop [l, t, r, b] that gives the asset the box's shape,
    centred (cover inside the box)."""
    if not asset_aspect or not box_aspect:
        return None
    if asset_aspect > box_aspect:            # asset wider: trim the sides
        w = box_aspect / asset_aspect
        return [round((1 - w) / 2, 4), 0.0, round((1 + w) / 2, 4), 1.0]
    h = asset_aspect / box_aspect
    return [0.0, round((1 - h) / 2, 4), 1.0, round((1 + h) / 2, 4)]
