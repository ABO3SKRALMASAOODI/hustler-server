"""#3014 (p6756 'ROBOTĘ / TYGODNIA', p6865 'DU COUP / MOI C'EST / À NICE'):
the hook title stacked its lines at a fixed line-height, so an ogonek ran
into the line below and a capital's accent into the line above (MOI read
MQI). Lines are now spaced by the measured ink of their own glyphs
(MG.stackGap). Measured on the rendered pixels: no connected piece of ink
is taller than one line's glyphs. On the old template both customers'
titles had one 1.31 em piece (two letters fused); now the tallest is 0.77 em."""
import io
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))

import pytest  # noqa: E402

BASE = {"y": 0.42, "exit": "none", "font": "Anton", "size": 1.3, "align": "center",
        "color": "#FFFFFF", "scrim": 0.0, "accent": "#FFD84D", "shadow": 0.0,
        "band_top": 0.0, "entrance": "cut", "base_size": 0.0, "treatment": "serif",
        "uppercase": True, "band_bottom": 0.0}
OUT_W, OUT_H = 720, 1280


def _pieces(png):
    """(canvas width, frame height, the heights of the connected ink pieces)."""
    from collections import deque

    import numpy as np
    from PIL import Image
    full = np.array(Image.open(io.BytesIO(png)).convert("RGBA"))[:, :, 3] > 60
    a = full[::2, ::2]  # half scale: the gaps measured are tens of pixels
    h, w = a.shape
    seen = np.zeros_like(a)
    heights, top, bottom = [], h, 0
    for y0, x0 in zip(*np.nonzero(a)):
        if seen[y0, x0]:
            continue
        seen[y0, x0] = True
        q, lo, hi = deque([(y0, x0)]), y0, y0
        while q:
            y, x = q.popleft()
            lo, hi = min(lo, y), max(hi, y)
            for ny in (y - 1, y, y + 1):
                for nx in (x - 1, x, x + 1):
                    if 0 <= ny < h and 0 <= nx < w and a[ny, nx] and not seen[ny, nx]:
                        seen[ny, nx] = True
                        q.append((ny, nx))
        heights.append(2 * (hi - lo + 1))
        top, bottom = min(top, 2 * lo), max(bottom, 2 * hi + 2)
    return full.shape[1], full.shape[0], heights, top, bottom


@pytest.mark.parametrize("text,font", [
    ("Du coup / moi *c'est* / à Nice", "Anton"),           # p6865
    ("Ósma *robotę* / tygodnia / półtora", "Anton"),       # p6756
    ("Ósma *robotę* / tygodnia / półtora", "Inter Display"),
    ("ŻÓŁĆ / ĘĄ ŚĆ / ÀÉÎ", "Bebas Neue"),
])
def test_no_mark_fuses_with_the_next_line(text, font):
    import motion_engine
    import motion_templates
    if not motion_engine.available():
        pytest.skip(motion_engine.unavailable_reason())
    item = {"id": "mg1", "template": "hook_title", "start": 0.0, "end": 3.0,
            "params": dict(BASE, text=text, font=font), "layer": "above_captions"}
    rep = motion_engine.probe([motion_templates.build_job(item, OUT_W, OUT_H, 30)], [[1.0]],
                              measure=_pieces)[0]
    assert not rep.get("errors"), rep.get("errors")
    assert rep["info"]["lines"] == 3
    w, h, heights, top, bottom = rep["measures"][0]
    em = rep["info"]["type_px"] * w / OUT_W
    assert max(heights) < 0.95 * em, (text, font, sorted(heights)[-3:], em)
    # the extra room keeps the block inside the frame
    assert top > 0 and bottom < h
