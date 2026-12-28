"""hook_title's type size without a browser (WAVE_A, 31 Oct 2026).

"Make the opening title a little bigger" rendered pixel-identical: the
template fits the widest line to the column, so a larger ``size`` only raised
a cap the type never reached, while the reply said "bigger". The template now
reads ``base_size`` (the size the lines were laid out at) and scales the type
by size / base_size, re-breaking into more lines when the width is full
(motion/templates/hook_title.html, ``choose``).

The agent image has no Chromium, so the write-time probe cannot read the
template's own measurement there (motion_engine.probe -> ``info``). This is
the same layout with estimated glyph widths, so the tool can tell the editor
what really changed: the type's size before and after, and its lines. It
mirrors the template's rules; widths are estimates (relative widths, which
decide the re-break and the ratio, are close; the absolute size is within
about 10%).
"""
import re
import unicodedata

MAXL = 4
GAP_PX = 6.0
LINE_H = 1.02
# average advance per character at 1 px font size (uppercase / mixed case)
_ADV = {"Anton": (0.47, 0.42), "Bebas Neue": (0.42, 0.40),
        "Archivo Black": (0.78, 0.66), "Montserrat": (0.72, 0.60),
        "Poppins": (0.70, 0.60), "Syne": (0.70, 0.60),
        "Plus Jakarta Sans": (0.68, 0.58), "Inter Display": (0.68, 0.58)}
_NARROW = set("IJ1.,'!:;|il")
_WIDE = set("MW@%mw")


# #3014 (p6865, 17 Dec 2026): "DU COUP / MOI C'EST / A NICE" drew the grave
# of the A into the O above (it read MQI). At line-height 1.02 a capital's
# mark rises about 0.17 em over its line box (Anton: marks top at 1.10 em,
# caps at 0.87 em, the line box top at 0.93 em above the baseline), past the
# bottom of the line above. The template now measures each line's drawn ink
# (canvas actualBoundingBox) and spaces a line down until its ink clears the
# line above by 0.06 em. These mirror that: a line with a marked capital is
# set MARK_ROOM em lower, and the block's ink starts FIRST_MARK em above the
# first line's box when that line carries one.
MARK_ROOM = 0.15
FIRST_MARK = 0.17


def _marked(line, upper):
    """True when the line draws a capital with a mark above its cap height
    (an accented capital, after the template's uppercase)."""
    t = line.replace("*", "")
    t = t.upper() if upper else t
    for ch in t:
        if ch.isalpha() and ch.isupper():
            d = unicodedata.normalize("NFD", ch)
            if len(d) > 1 and any(unicodedata.combining(c) for c in d[1:]):
                return True
    return False


def _marks(cand, params):
    """Extra block height in font sizes the marked lines take (lines after
    the first), as the template's measured spacing sets them."""
    upper = bool((params or {}).get("uppercase"))
    return MARK_ROOM * sum(1 for c in cand[1:] if _marked(c, upper))


def _lines(text):
    raw = re.sub(r"\s*/\s*", "\n", str(text or ""))
    return [s.strip() for s in raw.split("\n") if s.strip()][:3]


# #3186: the glyph-average widths below put p6865's title on two lines at
# 204 px where Chromium drew three at 233 px (0.36 of the frame tall, not
# 0.24). Widths are now measured on the bundled faces the template draws
# (Pillow advances, the template's letter-spacing and word margins); the
# averages stay only for a face that is not bundled.
_FILES = {"Anton": "Anton-Regular.ttf", "Bebas Neue": "BebasNeue-Regular.ttf",
          "Archivo Black": "ArchivoBlack-Regular.ttf", "Montserrat": "Montserrat-Bold.ttf",
          "Poppins": "Poppins-Black.ttf", "Syne": "Syne-ExtraBold.ttf",
          "Plus Jakarta Sans": "PlusJakartaSans-ExtraBold.ttf",
          "Inter Display": "InterDisplay-Black.ttf"}
_SERIF_ACC = "InstrumentSerif-Italic.ttf"
_FACES = {}


def _face(name):
    if name not in _FACES:
        import os
        try:
            from PIL import ImageFont
            _FACES[name] = ImageFont.truetype(
                os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts", name), 100)
        except Exception:  # noqa: BLE001 — the averages stand in
            _FACES[name] = None
    return _FACES[name]


def _measured_w(phrase, params):
    """Width of one line at a 100 px font on the bundled faces, or None."""
    font = str(params.get("font") or "Inter Display")
    face = _face(_FILES.get(font, ""))
    if face is None:
        return None
    upper = bool(params.get("uppercase"))
    serif = str(params.get("treatment") or "serif") == "serif"
    acc_face = _face(_SERIF_ACC) if serif else None
    track = 0.0 if font in ("Anton", "Bebas Neue") else -3.5     # .line letter-spacing
    total, words, in_star = 0.0, phrase.split(), False
    for k, w in enumerate(words):
        stars = w.count("*")
        acc = in_star or stars > 0
        if stars % 2:
            in_star = not in_star
        t = w.replace("*", "")
        t = t.upper() if upper else t
        if acc and serif and acc_face is not None:
            # .acc-serif: Instrument Serif italic at 1.2em, tracking -0.015em
            total += 1.2 * (acc_face.getlength(t) - 1.5 * len(t))
        else:
            total += face.getlength(t) + track * len(t)
        if k < len(words) - 1:
            total += 22.0           # .mg-w margin-right .22em
    return max(total, 1.0)


def _phrase_w(phrase, params):
    """Estimated width of one line at a 100 px font."""
    measured = _measured_w(phrase, params)
    if measured is not None:
        return measured
    font = str(params.get("font") or "Inter Display")
    upper = bool(params.get("uppercase"))
    adv_u, adv_l = _ADV.get(font, _ADV["Inter Display"])
    serif = str(params.get("treatment") or "serif") == "serif"
    total, words = 0.0, phrase.split()
    in_star = False
    for k, w in enumerate(words):
        stars = w.count("*")
        acc = in_star or stars > 0
        if stars % 2:
            in_star = not in_star
        t = w.replace("*", "")
        t = t.upper() if upper else t
        ww = 0.0
        for ch in t:
            a = adv_u if (upper or ch.isupper()) else adv_l
            ww += a * (0.55 if ch in _NARROW else 1.3 if ch in _WIDE else 1.0)
        if acc and serif:
            ww *= 1.2 * 0.78        # Instrument Serif italic, set 1.2em
        total += ww * 100.0
        if k < len(words) - 1:
            total += 22.0           # .mg-w margin-right .22em
    return max(total, 1.0)


def _cap(n, ls, u=1.0):
    return min((210 if n == 1 else 170 if n == 2 else 140) * ls, 150 * ls) * ls * u


def _base_room(params, W, H):
    """The height the base layout may fill: the frame's safe band around y
    (#2927: the template now holds the block to it)."""
    portrait = H > W
    lo, hi = H * (0.08 if portrait else 0.06), H * (0.86 if portrait else 0.92)
    try:
        c = H * float(params.get("y", 0.42))
        bt, bb = float(params.get("band_top") or 0), float(params.get("band_bottom") or 0)
    except (TypeError, ValueError):
        c, bt, bb = H * 0.42, 0.0, 0.0
    centred = 2.0 * min(c - lo, hi - c)
    if bb > bt and bb > 0:
        return max(H * (bb - bt), centred)
    return max(H * 0.2, centred)


def _auto(lines, params, max_w, ls, u=1.0, room=None):
    def fit(cand):
        f = max(40.0 * u, min(_cap(len(cand), ls, u),
                              max_w * 100.0 / max(_phrase_w(c, params) for c in cand)))
        if room:
            n = len(cand)
            h = (n * LINE_H + _marks(cand, params)) * f + GAP_PX * u * (n - 1)
            if h > room:
                f *= room / h
        return f
    if len(lines) != 1:
        return lines, fit(lines)
    ws = lines[0].split()
    best = (lines, fit(lines), fit(lines))
    if len(ws) < 3:
        return best[0], best[1]
    for a in range(1, len(ws)):
        two = [" ".join(ws[:a]), " ".join(ws[a:])]
        f2 = fit(two)
        if f2 / 1.25 > best[2]:
            best = (two, f2, f2 / 1.25)
        if len(ws) >= 5:
            for b in range(a + 1, len(ws)):
                three = [" ".join(ws[:a]), " ".join(ws[a:b]), " ".join(ws[b:])]
                f3 = fit(three)
                if f3 / 1.5 > best[2]:
                    best = (three, f3, f3 / 1.5)
    return best[0], best[1]


def _tokens(lines):
    out = []
    for li, line in enumerate(lines):
        ws = line.split()
        in_star = False
        for k, w in enumerate(ws):
            if w.count("*") % 2:
                in_star = not in_star
            out.append((w, k == len(ws) - 1 and li < len(lines) - 1,
                        k < len(ws) - 1 and not in_star))
    return out


def _splits(toks, n):
    import itertools
    forced = [i for i, t in enumerate(toks[:-1]) if t[1]]
    free = [i for i, t in enumerate(toks[:-1]) if not t[1] and t[2]]
    k = n - 1 - len(forced)
    if k < 0 or k > len(free):
        return
    for extra in itertools.islice(itertools.combinations(free, k), 600):
        cuts = sorted(forced + list(extra))
        ls, a = [], 0
        for c in cuts:
            ls.append(" ".join(t[0] for t in toks[a:c + 1]))
            a = c + 1
        ls.append(" ".join(t[0] for t in toks[a:]))
        yield ls


def estimate(params, W, H):
    """{"type_px", "lines", "base_px", "base_lines"} the template would draw
    at these params on a W x H canvas (estimated widths)."""
    out = layout(params, W, H)
    if not out:
        return None
    return {k: out[k] for k in ("type_px", "lines", "base_px", "base_lines")}


def ink_box(params, W, H):
    """(x0, y0, x1, y1) as fractions of the frame: the block the template
    draws at these params, marks included (#3186: the keep-out compared the
    face with the template's two-line example scaled by size, half the
    height of p6865's three-line title, so the title passed and covered the
    mouth). None when it cannot be laid out."""
    out = layout(params, W, H)
    if not out:
        return None
    params = params or {}
    u = min(W, H) / 1080.0
    ls, f = out["_lines"], out["type_px"]
    h = (len(ls) * LINE_H + _marks(ls, params)) * f + GAP_PX * u * (len(ls) - 1)
    top = out["_top"]
    if top is None:
        top = H * out["_y"] - h / 2.0
    if _marked(ls[0], bool(params.get("uppercase"))):
        top -= FIRST_MARK * f
        h += FIRST_MARK * f
    w = min(W - 140.0 * u, max(_phrase_w(c, params) for c in ls) * f / 100.0)
    if str(params.get("align") or "center") == "left":
        x0 = 70.0 * u
    else:
        x0 = (W - w) / 2.0
    return (round(x0 / W, 4), round(top / H, 4), round((x0 + w) / W, 4),
            round((top + h) / H, 4))


def layout(params, W, H):
    """The template's layout at these params: the estimate's fields plus
    ``_lines`` (the drawn lines), ``_y`` and ``_top`` (px, None = centred
    on y)."""
    params = dict(params or {})
    try:
        size = float(params.get("size", 1.0))
        base = float(params.get("base_size") or 0.0)
        y = float(params.get("y", 0.42))
    except (TypeError, ValueError):
        return None
    lines = _lines(params.get("text"))
    if not lines:
        return None
    ls = min(base or size, 1.6)
    gain = size / base if base else 1.0
    u = min(W, H) / 1080.0
    max_w = W - 140.0 * u
    ls0, f0 = _auto(lines, params, max_w, ls, u, _base_room(params, W, H))
    out = {"type_px": round(f0, 1), "lines": len(ls0), "base_px": round(f0, 1),
           "base_lines": len(ls0), "_lines": ls0, "_y": y, "_top": None}
    if not base or abs(gain - 1.0) < 0.005:
        return out
    target = f0 * gain
    h0 = (len(ls0) * LINE_H + _marks(ls0, params)) * f0 + GAP_PX * u * (len(ls0) - 1)
    portrait = H > W
    lo, hi = H * (0.08 if portrait else 0.06), H * (0.86 if portrait else 0.92)
    c0 = H * y
    t0, b0 = c0 - h0 / 2.0, c0 + h0 / 2.0
    try:
        bt, bb = float(params.get("band_top") or 0), float(params.get("band_bottom") or 0)
    except (TypeError, ValueError):
        bt = bb = 0.0
    banded = bb > bt and bb > 0
    if banded:
        lo, hi = max(lo, min(t0, H * bt)), min(hi, max(b0, H * bb))
        room = max(h0, hi - lo)
    else:
        room = max(h0, (hi - t0) if y >= 0.55 else (b0 - lo) if y <= 0.45
                   else 2.0 * min(c0 - lo, hi - c0))
    anchor = "band" if banded else "top" if y >= 0.55 else "bottom" if y <= 0.45 else "centre"

    def top_for(cand, f):
        """the template's topFor: where the re-laid block starts"""
        h = (len(cand) * LINE_H + _marks(cand, params)) * f + GAP_PX * u * (len(cand) - 1)
        if anchor == "band":
            return min(max(c0 - h / 2.0, lo), max(lo, hi - h))
        return t0 if anchor == "top" else (b0 - h) if anchor == "bottom" else c0 - h / 2.0
    if gain < 1.0:
        out["type_px"] = round(target, 1)
        out["_top"] = top_for(ls0, target)
        return out

    def fit_h(cand):
        n = len(cand)
        return (room - GAP_PX * u * (n - 1)) / (n * LINE_H + _marks(cand, params))

    def f_of(cand):
        return min(target, max_w * 100.0 / max(_phrase_w(c, params) for c in cand),
                   fit_h(cand))
    best = (ls0, f_of(ls0))
    if best[1] < target * 0.995:
        toks = _tokens(lines)
        for n in range(len(ls0) + 1, min(MAXL, len(toks)) + 1):
            bn = max(((c, f_of(c)) for c in _splits(toks, n)),
                     key=lambda x: x[1], default=None)
            if bn and bn[1] > best[1] * 1.02:
                best = bn
            if best[1] >= target * 0.995:
                break
    if best[1] < f0 * 1.04:
        return out
    out.update(type_px=round(best[1], 1), lines=len(best[0]), _lines=list(best[0]),
               _top=top_for(best[0], best[1]))
    return out
