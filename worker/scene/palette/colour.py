"""Selective colour: one hue kept in a grey world (Schindler's coat), and colour blooming back out of mono from
that hue. The kept hue is measured on the picture (its strongest colour) unless the ask names one."""
from ._util import arg, base_at, colour, ease, frames, num, uid

LAYER = "surface"


def _key(l1, ask, sense, f):
    c = colour(ask, "c")
    if c:
        return c
    sh = base_at(l1, f)
    if sh and sh.get("pic") not in (None, "plate"):
        return sense.hue(sh["pic"], float((sh.get("src") or [0, 0])[0]))
    return "#D2302A"


def keep_hue(l1, work, ask, sense):
    a, b = frames(l1, ask, default_len=45, min_len=6)
    key = _key(l1, ask, sense, (a + b) // 2)
    it = {"id": uid(l1, "pd_kh"), "k": "flash", "f": [a, b], "mode": "keep_hue", "c": key, "th": num(ask, "width", 0.07), "z": 20}
    return {"items": [it], "log": {"key": key}, "events": [{"f": a, "kind": "colour", "strength": 0.4}]}


FULL = 1.0      # the kept band's width at which every hue is kept and the chroma gate is open (common.glsl keep_hue)


def hold_frames(ask, n, fps=30.0):
    """The frames the grey holds before colour blooms out of it. ``hold`` is a share of the span (0-1); a model that
    writes a count (12, 6) means frames when the span holds that many, else seconds. Never more than 0.6 of the span,
    so the colour always comes back inside it (9 Dec, Raj Shamani: hold 12 was read as 12 spans, the grey outlasted
    every bloom and skin stayed grey-cyan with blue lips in 12, 16 and 21)."""
    h = num(ask, "hold", 0.35)
    if h > 1.0:
        k = h if h < n else h * float(fps)
    else:
        k = h * n
    return int(min(max(k, 1), 0.6 * n))


def bloom(l1, work, ask, sense):
    """Grey with one hue kept, then the band of kept hues widens until the whole picture is in its own colour."""
    a, b = frames(l1, ask, default_len=30, min_len=8)
    key = _key(l1, ask, sense, a)
    n = b - a
    hold = hold_frames(ask, n, float(l1.get("fps") or 30))
    th = [0.06] * hold + [round(v, 4) for v in ease(n - hold, 0.06, FULL)]
    th = (th + [FULL] * n)[:n]                  # one value a frame, exactly: the runtime reads the ramp by frame
    it = {"id": uid(l1, "pd_kb"), "k": "flash", "f": [a, b], "mode": "keep_hue", "c": key, "th": th, "z": 20}
    return {"items": [it], "log": {"key": key}, "events": [{"f": a + hold, "kind": "colour", "strength": 0.5}]}


DEVICES = {
    "keep_hue": {"plan": keep_hue, "needs": (), "fallback": (),
                 "card": "f c? width. The world in grey, one hue kept (measured: the picture's strongest colour). For the one "
                         "thing that matters in the frame: the red jersey, the brand, the money"},
    "colour_bloom": {"plan": bloom, "needs": (), "fallback": ("keep_hue",),
                     "card": "f c? hold. Grey with one hue, then colour blooms back out of it. For a turn to life, success arriving, "
                             "the present after the past"},
}
