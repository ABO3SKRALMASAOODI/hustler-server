"""Ticket #555: a text- and UI-dense upload made the index's picture lane
quadratic. spatial._text_regions compared every MSER glyph with every glyph
kept, and insets._pairs asked _covered to scan every edge segment for each
pair of parallel sides (1.8 billion comparisons on one 4.5-minute phone
video; the analysis took 831 s against a 600 s deadline). Both now look up
only nearby boxes / segments. These tests prove the answers are unchanged
and the work stays bounded on a dense frame."""
import random
import time

import numpy as np
import pytest

import insets
import spatial

cv2 = pytest.importorskip("cv2")


def _brute_covered(segs, pos, lo, hi, tol):
    spans = sorted((max(a, lo), min(b, hi)) for p, a, b in segs
                   if abs(p - pos) <= tol and min(b, hi) > max(a, lo))
    got, cur = 0, lo
    for a, b in spans:
        if b <= cur:
            continue
        got += b - max(a, cur)
        cur = b
    return got / float(max(1, hi - lo))


def test_indexed_covered_equals_the_scan():
    rnd = random.Random(555)
    segs = [(rnd.randrange(0, 640), a, a + rnd.randrange(5, 200))
            for a in (rnd.randrange(0, 360) for _ in range(3000))]
    idx = insets._ByPos(segs)
    for _ in range(2000):
        pos = rnd.randrange(0, 640)
        lo = rnd.randrange(0, 300)
        hi = lo + rnd.randrange(1, 300)
        tol = rnd.randrange(0, 6)
        assert insets._covered(idx, pos, lo, hi, tol) == \
            _brute_covered(segs, pos, lo, hi, tol)
        assert insets._covered(segs, pos, lo, hi, tol) == \
            _brute_covered(segs, pos, lo, hi, tol)


def _dense_frame(w=640, h=360, seed=555):
    rnd = random.Random(seed)
    img = np.full((h, w), 235, np.uint8)
    for y in range(8, h - 12, 14):           # a screen full of small type
        x = 6
        while x < w - 40:
            word = "".join(rnd.choice("ABCDEFGHKMNPRSTUVWXYZ0123456789")
                           for _ in range(rnd.randrange(2, 7)))
            cv2.putText(img, word, (x, y + 10), cv2.FONT_HERSHEY_SIMPLEX,
                        0.33, 20, 1, cv2.LINE_AA)
            x += 12 + 7 * len(word)
    for _ in range(40):                       # UI panels and rules
        x0, y0 = rnd.randrange(0, w - 60), rnd.randrange(0, h - 40)
        cv2.rectangle(img, (x0, y0), (x0 + rnd.randrange(40, 300),
                      y0 + rnd.randrange(30, 200)), rnd.randrange(0, 120), 1)
    return img


def _brute_distinct(cands):
    chars = []
    for box in cands:
        if any(spatial._iou(box, old) > 0.72 for old in chars):
            continue
        chars.append(box)
    return chars


def test_distinct_glyphs_equal_the_all_pairs_scan():
    rnd = random.Random(1210)
    cands = []
    for _ in range(4000):                     # glyphs, many nested twice
        x, y = rnd.randrange(0, 620), rnd.randrange(0, 340)
        bw, bh = rnd.randrange(2, 40), rnd.randrange(4, 30)
        cands.append((x, y, x + bw, y + bh))
        if rnd.random() < .5:
            d = rnd.randrange(0, 2)
            cands.append((x + d, y + d, x + bw - d + 1, y + bh))
    assert spatial._distinct_glyphs(cands) == _brute_distinct(cands)


def test_text_regions_on_a_dense_frame_stay_fast():
    gray = _dense_frame()
    t = time.perf_counter()
    regions = spatial._text_regions(cv2, gray)
    assert time.perf_counter() - t < 5.0
    assert regions                            # the type is still found


def test_insets_pairs_bounded_on_a_dense_frame():
    gray = _dense_frame()
    t = time.perf_counter()
    insets.rects_in(gray)
    assert time.perf_counter() - t < 5.0
