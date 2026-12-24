"""Stacked title lines spaced from the shaped height of the script drawn (#2399).

p6556: a Hindi first cut drew 'कक्षा आकलन' and 'दो अहम सवाल' as two title items
0.061 of the frame apart, spaced for Latin capitals. Neither face (Inter
Display Black, Plus Jakarta Sans) has Devanagari, so the renderer drew a
fallback whose matras rise above and fall below the Latin line: the lines
overlapped (0.1-0.5 s, again at 19.9 s).

Here a title whose face lacks the script it writes takes a bundled face that
has every glyph (so the face drawn is the face measured), and lines shown
together, one above the other, are spaced from their measured ink heights.
Measurement only: Pillow on the bundled fonts.
"""

import os

from PIL import ImageFont

FONTS_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "fonts")
GAP = 0.18            # clear space between two lines, a share of the smaller line's height
SAME_COLUMN = 0.2     # x centres this close (frame share) stack
_CMAPS = {}


def _files():
    out = {}
    try:
        names = sorted(os.listdir(FONTS_DIR))
    except OSError:
        return out
    for fn in names:
        if not fn.lower().endswith((".ttf", ".otf")):
            continue
        path = os.path.join(FONTS_DIR, fn)
        try:
            fam = ImageFont.truetype(path, 32).getname()
        except OSError:
            continue
        key = "".join(f"{fam[0]} {fam[1]}".lower().split())
        out.setdefault(key, path)
        out.setdefault("".join(fam[0].lower().split()), path)
        out.setdefault("".join(os.path.splitext(fn)[0].replace("-", "").lower().split()), path)
    return out


def _cmap(path):
    if path not in _CMAPS:
        try:
            from fontTools.ttLib import TTFont
            _CMAPS[path] = set(TTFont(path, lazy=True).getBestCmap() or {})
        except Exception:  # noqa: BLE001 - unknown coverage
            _CMAPS[path] = None
    return _CMAPS[path]


def _path_for(family):
    files = _files()
    return files.get("".join(str(family or "").lower().split()))


def covers(path, text):
    cm = _cmap(path) if path else None
    if cm is None:
        return None
    return all(ord(c) in cm or c.isspace() for c in str(text or ""))


def face_for(family, text):
    """(family, path): the item's own face when it has every glyph of text,
    else the first bundled face that does (heaviest first), else its own."""
    own = _path_for(family)
    if own is None or covers(own, text) is not False:
        return family, own
    for fn in sorted(os.listdir(FONTS_DIR), key=lambda f: ("Black" not in f, "ExtraBold" not in f, f)):
        path = os.path.join(FONTS_DIR, fn)
        if fn.lower().endswith((".ttf", ".otf")) and covers(path, text):
            fam, style = ImageFont.truetype(path, 32).getname()
            name = fam if str(style).lower() in ("", "regular") else f"{fam} {style}"
            return name, path
    return family, own


def ink_height(path, text, px):
    """Pixel height of the shaped ink of text at px, or None."""
    try:
        f = ImageFont.truetype(path, max(4, int(round(px))))
        x0, y0, x1, y1 = f.getbbox(str(text))
        return float(y1 - y0)
    except Exception:  # noqa: BLE001
        return None


def _span(t):
    try:
        return float(t["start"]), float(t["end"])
    except (KeyError, TypeError, ValueError):
        return None


def _num(v):
    return v[-1]["v"] if isinstance(v, list) and v and isinstance(v[-1], dict) else v


def space_stacks(texts, W, H):
    """(texts, n moved): faces fixed for their script; stacked lines spaced."""
    out = [dict(t) for t in texts or []]
    moved = 0
    side = float(min(W, H))
    meta = []
    for t in out:
        fam, path = face_for(t.get("font"), t.get("text"))
        if fam != t.get("font") and path:
            t["font"] = fam
            moved += 1
        px = float(t.get("font_size") or 0.05) * side
        h = ink_height(path, t.get("text"), px) if path else None
        meta.append((t, h))
    for i, (a, ha) in enumerate(meta):
        for b, hb in meta[i + 1:]:
            sa, sb = _span(a), _span(b)
            if not sa or not sb or ha is None or hb is None:
                continue
            if not (sa[0] < sb[1] and sb[0] < sa[1]):
                continue
            xa, xb = _num(a.get("x")), _num(b.get("x"))
            ya, yb = _num(a.get("y")), _num(b.get("y"))
            if not all(isinstance(v, (int, float)) for v in (xa, xb, ya, yb)):
                continue
            if abs(xa - xb) > SAME_COLUMN:
                continue
            top, low, ht, hl = (a, b, ha, hb) if ya <= yb else (b, a, hb, ha)
            need = (ht + hl) / 2.0 + GAP * min(ht, hl)
            have = abs(yb - ya) * H
            if have >= need:
                continue
            push = (need - have) / H
            # spread the move: the upper line rises half, the lower falls half
            top["y"] = round(max(0.02, _num(top["y"]) - push / 2), 4) if not isinstance(top["y"], list) else top["y"]
            low["y"] = round(min(0.98, _num(low["y"]) + push / 2), 4) if not isinstance(low["y"], list) else low["y"]
            moved += 1
    return out, moved
