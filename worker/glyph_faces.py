"""Every drawn text is set in a face that holds all of its characters.

p6889 (replay q1226-land-fc2, land build 091f44cb9): the first cut's hook
title was Chinese and drew as nine missing-character boxes from 0 to 1.4 s,
while the reply quoted it as readable. The Director gave the display word its
film face (Anton, Latin only) and libass drew .notdef boxes: it does not fall
back glyph by glyph where its font provider cannot (measured with the
Gauntlet's ffmpeg: Anton -> boxes; "Noto Sans CJK SC" by name alone -> boxes;
the same name with its file in fontsdir -> the characters).

Here nothing reads the language. For each text, the characters its own face
lacks are found by asking that face's character map; each such run is set
WHOLE in one installed face whose map holds every character of the run (so
HarfBuzz shapes the run in one face: Arabic joins, Devanagari conjuncts
form), the one nearest the own face's weight, so a heavy display title gets
the heavy fallback. The fonts a file uses outside the bundled folder are
listed in the file itself (``; valmera-font: <path>``), and fonts_dir_for()
gives libass a folder that holds them.
"""

import hashlib
import os
import threading

WORKER = os.path.dirname(os.path.abspath(__file__))
FONT_TAG = "; valmera-font: "
_lock = threading.Lock()
_FACES = None
_OWN = {}


def font_dirs():
    return [d for d in (
        os.environ.get("VALMERA_FONTS") or os.path.join(WORKER, "fonts"),
        os.path.join(WORKER, "motion", "fonts"),
        os.environ.get("VALMERA_SCRIPT_FONTS") or "/usr/share/fonts/truetype/noto",
        os.environ.get("VALMERA_CJK_FONTS") or "/usr/share/fonts/opentype/noto")
        if d and os.path.isdir(d)]


def _face_rows(path):
    """[(family, weight, italic, cmap set)] of every face in a font file."""
    from fontTools.ttLib import TTCollection, TTFont
    if path.lower().endswith(".ttc"):
        fonts = TTCollection(path, lazy=True).fonts
    else:
        fonts = [TTFont(path, lazy=True)]
    out = []
    for f in fonts:
        try:
            name = f["name"]
            fam = name.getDebugName(16) or name.getDebugName(1)
            os2 = f["OS/2"] if "OS/2" in f else None
            weight = int(getattr(os2, "usWeightClass", 400) or 400)
            italic = bool(getattr(os2, "fsSelection", 0) & 1) if os2 is not None else False
            cm = set(f.getBestCmap() or {})
        except Exception:  # noqa: BLE001 - an unreadable face is skipped
            continue
        if fam and cm:
            out.append((fam, weight, italic, cm))
    return out


def faces():
    """Every installed face: [{path, family, weight, italic, cmap}], read once."""
    global _FACES
    with _lock:
        if _FACES is None:
            rows = []
            for d in font_dirs():
                for fn in sorted(os.listdir(d)):
                    if not fn.lower().endswith((".ttf", ".otf", ".ttc")):
                        continue
                    path = os.path.join(d, fn)
                    try:
                        for fam, w, it, cm in _face_rows(path):
                            rows.append({"path": path, "family": fam, "weight": w,
                                         "italic": it, "cmap": cm})
                    except Exception:  # noqa: BLE001
                        continue
            _FACES = rows
        return _FACES


def own_face(family):
    """The installed face a family name draws with (cmap, weight), or None."""
    key = "".join(str(family or "").lower().split())
    if key in _OWN:
        return _OWN[key]
    hit = None
    for f in faces():
        if "".join(f["family"].lower().split()) == key:
            if hit is None or abs(f["weight"] - 700) < abs(hit["weight"] - 700):
                hit = f
    if hit is None:
        # "Poppins Black" style names: the family plus a weight word
        for f in faces():
            fam = "".join(f["family"].lower().split())
            if key.startswith(fam) and (hit is None or len(f["family"]) > len(hit["family"])):
                hit = f
    _OWN[key] = hit
    return hit


def face_for_run(run, weight=700, italic=False):
    """The installed face that holds every character of ``run``, nearest in
    weight (then upright before italic, the bundled folder first), or None."""
    need = {ord(c) for c in run if not c.isspace()}
    best, key = None, None
    for i, f in enumerate(faces()):
        if not need <= f["cmap"]:
            continue
        k = (abs(f["weight"] - weight), f["italic"] != italic, i)
        if key is None or k < key:
            best, key = f, k
    return best


def cover_ass(text, family, weight_floor=700):
    """(ASS text, [font paths]): ``text`` with every run of characters the
    face ``family`` lacks set whole in a face that holds the run. Override
    blocks are kept as written; a \\fn inside them moves the own face."""
    if not text or all(ord(c) < 128 for c in text):
        return text, []
    own = own_face(family)
    if own is None:
        return text, []
    cur_fam, cur = family, own
    out, used, i, n = [], [], 0, len(text)

    def lacks(c):
        return not c.isspace() and ord(c) not in cur["cmap"]

    while i < n:
        c = text[i]
        if c == "{":
            j = text.find("}", i)
            j = n - 1 if j < 0 else j
            block = text[i:j + 1]
            for part in block.strip("{}").split("\\")[1:]:
                if part.startswith("fn"):
                    fam = part[2:] or family
                    got = own_face(fam)
                    if got is not None:
                        cur_fam, cur = fam, got
            out.append(block)
            i = j + 1
            continue
        if c == "\\" or not lacks(c):
            out.append(c)
            i += 1
            continue
        j, last = i, i
        while j < n and text[j] != "{" and text[j:j + 2] not in ("\\N", "\\n", "\\h"):
            if lacks(text[j]):
                last = j
            elif not text[j].isspace() and text[j] not in "-'’.,!?:;":
                break
            j += 1
        run = text[i:last + 1]
        # display type here is drawn bold (a heavy face like Anton declares
        # 400): the fallback is at least bold
        face = face_for_run(run, max(cur["weight"], weight_floor), cur["italic"])
        if face is None or face["family"] == cur_fam:
            out.append(run)
        else:
            out.append("{\\fn" + face["family"] + "}" + run + "{\\fn" + cur_fam + "}")
            used.append(face["path"])
        i = last + 1
    return "".join(out), used


def tag_lines(paths):
    """The ``; valmera-font:`` lines a file carries for the fonts it uses."""
    bundled = os.path.realpath(os.environ.get("VALMERA_FONTS") or os.path.join(WORKER, "fonts"))
    seen, out = set(), []
    for p in paths:
        rp = os.path.realpath(p)
        if rp in seen or os.path.dirname(rp) == bundled:
            continue
        seen.add(rp)
        out.append(f"{FONT_TAG}{rp}\n")
    return "".join(out)


def fonts_dir_for(base_dir, *ass_paths):
    """A fonts folder for libass that holds ``base_dir``'s fonts and every
    font the ASS files list (beside the first file; ``base_dir`` itself
    when they list none)."""
    extra = []
    for ap in ass_paths:
        if not ap or not os.path.exists(ap):
            continue
        try:
            with open(ap, encoding="utf-8", errors="replace") as fh:
                for line in fh:
                    if line.startswith(FONT_TAG):
                        p = line[len(FONT_TAG):].strip()
                        if os.path.exists(p) and p not in extra:
                            extra.append(p)
                    elif line.startswith("[Events]"):
                        break
        except OSError:
            continue
    if not extra:
        return base_dir
    first = next(p for p in ass_paths if p and os.path.exists(p))
    tag = hashlib.sha1("|".join(sorted(extra)).encode()).hexdigest()[:10]
    d = os.path.join(os.path.dirname(os.path.abspath(first)), f"fonts_{tag}")
    if not os.path.isdir(d):
        os.makedirs(d, exist_ok=True)
        for fn in os.listdir(base_dir):
            src = os.path.join(base_dir, fn)
            dst = os.path.join(d, fn)
            if os.path.isfile(src) and not os.path.exists(dst):
                os.symlink(src, dst)
        for p in extra:
            dst = os.path.join(d, os.path.basename(p))
            if not os.path.exists(dst):
                os.symlink(p, dst)
    return d
