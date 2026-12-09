"""Every laid device measured on the rendered pixels, and the repair each failure calls for (9 Dec 2026, Raj Shamani
rating, cause 3: 17 of 21 films shipped a broken device render and nothing looked at a frame).

    python -m scene.palette.verify --film FILM.mp4 --scene LAID.json --log devices_log.json --out verify.json

One measurement a kind of fault, by signal on the exported frames (no model; nothing here reads a word's meaning):

    skin      inside the faces the frame shows (YuNet), the skin's hue and colour: a face turned cyan or blue, or a face
              a colour device left grey where it should have bloomed back to colour
    contrast  each word on screen against what stands behind it, on the word's own drawn box (the final text layout):
              white on white under a negative, dark on dark under a marker that is not there
    bar       a highlight's bar drawn with its word inside it (never an empty bar)
    grid      every tile of a grid drawn with a picture once the grid has built
    frozen    a device's span that stands still (a card or page held with nothing moving)
    overlap   two words of different owners on the same pixels, or a word on the watermark

A failure is never a veto and never a drop: it names the device's ask and its repair, ``{"set": {...}}`` (the same
device again with corrected parameters) or ``{"dev": name}`` (the next device of its fallback chain, the Director's
own next choice). The workflow applies the repairs to the scene's asks, lays and draws the film again
(``_shell/chain.render``), and measures again.
"""
import argparse
import copy
import json
import os
import subprocess

import numpy as np

FREEZE_S = 1.5          # a device's span that stands still this long has frozen
FREEZE_DIFF = 0.15      # mean absolute change a frame (0-255, frames read 72x128) under which nothing moved
CONTRAST_MIN = 1.5      # a word's ink against its ground, WCAG ratio, under which it cannot be read
BLUE_SKIN = 0.25        # share of a face's skin in cyan-blue hues (150-290 degrees) that reads as a broken grade
GREY_SKIN = 0.035       # a face's mean chroma under which it is grey
SAMPLE_W, SAMPLE_H = 540, 960
SELECT_CHUNK = 24       # frames picked in one decode
SETTLE_F = 8            # a word is read this many frames after it lands (past its entrance)
DARK_INK, LIGHT_INK = "#0B0A09", "#F6F1E7"
NEG_FAMILY = ("neg", "neg_hold", "neg_world", "neg_split", "flip", "tear", "invert")
# surfaces that recolour every face by design: the face's hue is theirs, not a fault
FRAME_SURFACES = ("mono", "gate", "crt", "thermal", "threshold", "halftone", "xray", "blueprint", "night_vision",
                  "posterise", "solarise", "line", "neg", "rew", "vhs", "projector", "led", "xerox", "paper", "tear")


def ff():
    from .. import reader
    return os.environ.get("FFMPEG_BIN", reader.FF)


def small_frames(film):
    from .measure import frames
    arr, fps = frames(film)
    return arr.astype(np.float32).mean(axis=3), fps


def sample_frames(film, idx, w=SAMPLE_W, h=SAMPLE_H):
    """{frame index: (h, w, 3) uint8} for the frames asked, decoded in one pass."""
    idx = sorted({int(i) for i in idx if i >= 0})
    out = {}
    for c in range(0, len(idx), SELECT_CHUNK):        # ffmpeg's expression parser takes a few dozen terms at a time
        part = idx[c:c + SELECT_CHUNK]
        sel = "+".join(f"eq(n\\,{i})" for i in part)
        p = subprocess.run([ff(), "-nostdin", "-v", "error", "-i", film, "-an", "-vf", f"select={sel},scale={w}:{h}:flags=area",
                            "-fps_mode", "passthrough", "-pix_fmt", "rgb24", "-f", "rawvideo", "-"], capture_output=True, check=True)
        a = np.frombuffer(p.stdout, np.uint8)
        n = a.size // (w * h * 3)
        got = a[:n * w * h * 3].reshape(n, h, w, 3)
        out.update({i: got[k] for k, i in enumerate(part[:n])})
    return out


# ----------------------------------------------------------------- faces and skin

_DET = {}


def detector(w=SAMPLE_W, h=SAMPLE_H):
    import cv2
    if (w, h) in _DET:
        return _DET[(w, h)]
    from .sense import yunet_path
    model = yunet_path()
    if not model or not os.path.exists(model) or not hasattr(cv2, "FaceDetectorYN"):
        _DET[(w, h)] = None
        return None
    _DET[(w, h)] = cv2.FaceDetectorYN.create(model, "", (w, h), 0.7, 0.3, 50)
    return _DET[(w, h)]


def faces(img):
    det = detector(img.shape[1], img.shape[0])
    if det is None:
        return None
    import cv2
    _, got = det.detect(cv2.cvtColor(img, cv2.COLOR_RGB2BGR))
    out = []
    for r in got if got is not None else []:
        x, y, w, h = [float(v) for v in r[:4]]
        if w >= 40 and h >= 40:
            out.append((x, y, w, h))
    return out


def skin(img, box):
    """{"blue": share of the face's coloured skin in cyan-blue hues, "chroma": its mean chroma, "rgb": its mean colour}
    over the face's middle (cheeks, nose, mouth), frame values 0-1."""
    x, y, w, h = box
    x0, x1 = int(max(x + 0.25 * w, 0)), int(min(x + 0.75 * w, img.shape[1]))
    y0, y1 = int(max(y + 0.35 * h, 0)), int(min(y + 0.85 * h, img.shape[0]))
    if x1 - x0 < 6 or y1 - y0 < 6:
        return None
    px = img[y0:y1, x0:x1].reshape(-1, 3).astype(np.float32) / 255.0
    mx, mn = px.max(axis=1), px.min(axis=1)
    c = mx - mn
    r, g, b = px[:, 0], px[:, 1], px[:, 2]
    d = np.maximum(c, 1e-6)
    hue = np.where(mx == r, ((g - b) / d) % 6, np.where(mx == g, (b - r) / d + 2, (r - g) / d + 4)) / 6.0
    coloured = c > 0.06
    blue = float(((hue >= 150 / 360) & (hue <= 290 / 360) & coloured).sum() / max(coloured.sum(), 1)) if coloured.sum() > 20 else 0.0
    return {"blue": round(blue, 3), "chroma": round(float(c.mean()), 4), "rgb": [round(float(v), 4) for v in px.mean(axis=0)]}


def hexof(rgb):
    return "#" + "".join(f"{int(round(min(max(v, 0), 1) * 255)):02X}" for v in rgb)


# ----------------------------------------------------------------- words

def resolved(l1):
    """The scene's items where the renderer draws them: every curve baked and, for a workflow film, the final text layout
    run (scene.compile does the same before it draws)."""
    from .. import compile as C
    from ..plan import KINDS
    W, H = [int(x) for x in (l1.get("frame") or [1080, 1920])]
    d = {"frame": [W, H], "fps": float(l1.get("fps") or 30), "dur_f": int(l1["dur_f"]),
         "voices": copy.deepcopy(l1.get("voices") or {}),
         "items": [copy.deepcopy(it) for it in (l1.get("items") or []) if it.get("k") in KINDS], "assets": {}}
    warn = []
    for it in d["items"]:
        it["f"] = [int(it["f"][0]), int(it["f"][1])]
        try:
            C._bake_item(it, warn)
        except Exception:       # noqa: BLE001 - an item that does not bake is measured as written
            pass
    if l1.get("workflow_text_layout"):
        try:
            from ..text_layout import resolve
            resolve(d, l1.get("speaker_layout"))
        except Exception:       # noqa: BLE001 - the layout as laid
            pass
    return d


def lum_of(rgb):
    r, g, b = [((c / 12.92) if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4) for c in rgb]
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def rgb_of(hexc):
    s = str(hexc or "#FFFFFF").lstrip("#")
    if len(s) == 3:
        s = "".join(ch * 2 for ch in s)
    try:
        return [int(s[i:i + 2], 16) / 255.0 for i in (0, 2, 4)]
    except ValueError:
        return [1.0, 1.0, 1.0]


def word_contrast(img, box, ink, ground_too=False):
    """WCAG ratio of a word's ink against the ground under its drawn box (frame fractions), or None when the box is off
    the frame. The ground is what in the box is not the ink: the plate, the stroke, the picture. ``ground_too``: (ratio,
    the ground's relative luminance)."""
    H_, W_ = img.shape[:2]
    x0, y0, x1, y1 = int(max(box[0] * W_, 0)), int(max(box[1] * H_, 0)), int(min(box[2] * W_, W_)), int(min(box[3] * H_, H_))
    if x1 - x0 < 4 or y1 - y0 < 4:
        return None
    px = img[y0:y1, x0:x1].reshape(-1, 3).astype(np.float32) / 255.0
    lin = np.where(px <= 0.04045, px / 12.92, ((px + 0.055) / 1.055) ** 2.4)
    L = lin @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    Li = lum_of(rgb_of(ink))
    ground = L[np.abs(L - Li) > 0.18]
    if ground.size < 0.12 * L.size:
        Lb = float(np.median(L))
    else:
        Lb = float(np.median(ground))
    hi, lo = max(Li, Lb), min(Li, Lb)
    r = round((hi + 0.05) / (lo + 0.05), 3)
    return (r, Lb) if ground_too else r


def visible(it, f):
    from ..plan import A
    lo, hi = it["f"]
    if not (lo <= f < hi) or f < it.get("on", lo):
        return False
    try:
        return float(A(it.get("op", 1), f, lo)) > 0.5 and float(A(it.get("s", 1), f, lo)) > 0.2
    except (TypeError, ValueError):
        return True


def owner(item_id, asks):
    """The ask whose device laid an item (its id, or its id's prefix before the device's own suffix)."""
    iid = str(item_id)
    best = None
    for a in asks:
        if iid == a or iid.startswith(a + ".") or iid.startswith(a + "~") or (iid.startswith(a) and len(iid) > len(a)
                                                                               and not iid[len(a)].isdigit()):
            if best is None or len(a) > len(best):
                best = a
    return best


def overlap(a, b):
    w = min(a[2], b[2]) - max(a[0], b[0])
    h = min(a[3], b[3]) - max(a[1], b[1])
    if w <= 0 or h <= 0:
        return 0.0
    area = min((a[2] - a[0]) * (a[3] - a[1]), (b[2] - b[0]) * (b[3] - b[1]))
    return w * h / max(area, 1e-9)


# ----------------------------------------------------------------- the measurements

def runs_below(d, thr):
    """[(first, last+1)] runs of indices where d < thr."""
    out, f0 = [], None
    for i, v in enumerate(list(d) + [thr + 1]):
        if v < thr and f0 is None:
            f0 = i
        elif v >= thr and f0 is not None:
            out.append((f0, i))
            f0 = None
    return out


def frozen(g, fps, a, b):
    """(first frame, frames) of the longest still stretch inside [a, b), or None."""
    if b - a < 3 or b > len(g):
        b = min(b, len(g))
        if b - a < 3:
            return None
    d = np.abs(g[a + 1:b] - g[a:b - 1]).reshape(b - a - 1, -1).mean(axis=1)
    runs = runs_below(d, FREEZE_DIFF)
    if not runs:
        return None
    s, e = max(runs, key=lambda r: r[1] - r[0])
    n = e - s + 1
    return (a + s, n) if n >= int(round(FREEZE_S * fps)) else None


LIGHT_DEVICES = ("white", "black", "strobe", "flash", "light_leak", "glow", "lamp", "spotlight", "burn")
RELIT_SURFACES = ("neg", "threshold", "halftone", "xray", "blueprint", "solarise", "posterise", "line", "thermal", "night_vision")


def relights(dev, surface=""):
    """A device that changes the light under the words (a negative, a white or black frame, a frame re-rendered): a word
    it leaves unreadable is its fault. A black-and-white or colour finish keeps the picture's light, so a caption hard to
    read over it was hard to read before it."""
    return dev in NEG_FAMILY or dev in LIGHT_DEVICES or (dev == "finish" and surface in RELIT_SURFACES)


def next_device(dev, tried=()):
    from . import DEVICES, _discover
    _discover()
    for f in (DEVICES.get(dev) or {}).get("fallback") or ():
        if f not in tried and f != dev and f in DEVICES:
            return f
    return None


def layer_of(dev):
    from . import DEVICES, _discover
    _discover()
    return (DEVICES.get(dev) or {}).get("layer")


def verify(film, l1, log):
    """{"devices": [per device: its measurements], "failures": [...], "repairs": [...], "measured": {...}}."""
    g, fps = small_frames(film)
    n = len(g)
    rows = [r for r in log or [] if r.get("done") and isinstance(r.get("f"), (list, tuple)) and len(r["f"]) == 2]
    asks = [str(r["id"]) for r in rows]
    d = resolved(l1)
    W, H = d["frame"]
    words = [it for it in d["items"] if it.get("k") == "word" and str(it.get("t") or "").strip()]
    marks = [it for it in d["items"] if it.get("k") == "flash" and it.get("underline_for")]
    hosts = {it["id"]: it for it in words}
    from .kit import MARK, item_box
    from ..plan import A, AR
    want = {}
    spans = {}
    for r in rows:
        a, b = max(int(r["f"][0]), 0), min(int(r["f"][1]), n)
        if b <= a:
            continue
        spans[r["id"]] = (a, b)
        k = b - a
        for f in {a + int(0.15 * k), a + k // 2, max(b - 1 - int(0.1 * k), a)} | ({min(b + 3, n - 1)} if b + 3 < n else set()):
            want.setdefault(f, set()).add(r["id"])
    settled = {}                        # a device's own word, read once it has landed (its entrance blurs, grows, fades in)
    for it in words:
        o = owner(it["id"], asks)
        if o is None:
            continue
        lo, hi = int(it["f"][0]), int(it["f"][1])
        on = max(lo, int(it.get("on", lo)))
        if hi - on < SETTLE_F:
            continue                    # a stage of its performance (a 2-frame hit, a flash of the word), not a line to read
        f = min(max(on + SETTLE_F, (on + hi) // 2), hi - 1)
        if 0 <= f < n:
            settled[it["id"]] = f
            want.setdefault(f, set()).add(o)
    imgs = sample_frames(film, list(want))
    out, failures = [], []
    for r in rows:
        if r["id"] not in spans:
            continue
        a, b = spans[r["id"]]
        dev = str(r.get("landed") or r.get("dev"))
        surface = str((r.get("log") or {}).get("surface") or "")
        m = {"id": r["id"], "dev": dev, "f": [a, b]}
        fails = []
        # frozen
        fz = frozen(g, fps, a, b)
        m["frozen"] = list(fz) if fz else None
        if fz and layer_of(dev) not in ("surface", "look"):
            fails.append(dict(check="frozen", frames=[fz[0], fz[0] + fz[1]],
                              detail=f"the picture stands still {fz[1] / fps:.1f} s from frame {fz[0]}",
                              repair={"set": {"f": [a, fz[0] + int(round(0.5 * fps))]}}))
        own_f = {f for w, f in settled.items() if owner(w, asks) == r["id"]}
        samples = sorted(f for f, ids in want.items() if r["id"] in ids and (a <= f < b or f in own_f) and f in imgs)
        # skin
        recolours = dev in NEG_FAMILY or surface in FRAME_SURFACES or (dev == "finish" and surface != "bloom")
        skins = []
        if not recolours:
            for f in samples:
                fs = faces(imgs[f])
                if fs is None:
                    m["skin"] = "unmeasured: no face model here"
                    break
                for box in fs:
                    s = skin(imgs[f], box)
                    if s:
                        skins.append(dict(f=f, **s))
            if skins:
                m["skin"] = skins
                worst = max(skins, key=lambda s: s["blue"])
                if worst["blue"] > BLUE_SKIN:
                    fails.append(dict(check="skin", frames=[worst["f"], worst["f"] + 1],
                                      detail=f"{worst['blue']:.0%} of a face's skin turned cyan-blue at frame {worst['f']}",
                                      repair=_skin_repair(dev, imgs, want, r["id"], b)))
                blooms = dev in ("colour_bloom",) or (dev == "finish" and surface == "bloom")
                last = [s for s in skins if s["f"] == max(x["f"] for x in skins)]
                after = _after_chroma(imgs, b, n)
                if blooms and last and after and max(s["chroma"] for s in last) < GREY_SKIN and after > 2 * GREY_SKIN:
                    fails.append(dict(check="skin", frames=[last[0]["f"], b],
                                      detail=f"the face is still grey at the bloom's end (chroma {max(s['chroma'] for s in last):.3f}, "
                                             f"{after:.3f} after it)", repair=_skin_repair(dev, imgs, want, r["id"], b)))
        # contrast, overlap and the watermark: every word on screen in the span
        con = []
        for f in samples:
            on = [it for it in words if visible(it, f)]
            boxes = []
            for it in on:
                try:
                    box = item_box(it, d["voices"], W, H, f)
                except Exception:       # noqa: BLE001 - a word the shaper cannot measure here
                    box = None
                if not box:
                    continue
                boxes.append((it, box))
                mine = owner(it["id"], asks) == r["id"]
                if mine and settled.get(it["id"]) != f:
                    continue                    # its own words are read where they have landed, never mid-entrance
                got = word_contrast(imgs[f], box, it.get("ink"), ground_too=True)
                if got is None:
                    continue
                c, ground = got
                con.append(dict(f=f, word=str(it["t"])[:40], role=it.get("role"), ratio=c, own=mine))
                if c < CONTRAST_MIN and (mine or relights(dev, surface)):
                    # its own words take the ink that reads on that ground (corrected parameters); a highlight takes the
                    # underline; a caption a relighting device left unreadable takes that device's next
                    fix = {"style": "under"} if dev == "highlight" else ({"ink": DARK_INK if ground > 0.25 else LIGHT_INK} if mine else None)
                    fails.append(dict(check="contrast", frames=[f, f + 1], word=str(it["t"])[:40],
                                      detail=f"'{str(it['t'])[:30]}' reads {c:.2f}:1 against its ground at frame {f}",
                                      repair=_next_or_set(dev, r, fix)))
            for i, (p, pb) in enumerate(boxes):
                po = owner(p["id"], asks)
                if po == r["id"] and (overlap(pb, MARK) > 0.0 or pb[0] < -0.005 or pb[2] > 1.005 or pb[1] < -0.005 or pb[3] > 1.005):
                    fails.append(dict(check="overlap", frames=[f, f + 1], word=str(p["t"])[:40],
                                      detail=f"'{str(p['t'])[:30]}' touches the watermark or leaves the frame at frame {f}",
                                      repair=_next_or_set(dev, r, {"seat": [0.5, 0.36]})))
                for q, qb in boxes[i + 1:]:
                    qo = owner(q["id"], asks)
                    if po == qo or r["id"] not in (po, qo) or p.get("text_group") and p.get("text_group") == q.get("text_group"):
                        continue
                    if overlap(pb, qb) > 0.25:
                        fails.append(dict(check="overlap", frames=[f, f + 1], word=f"{str(p['t'])[:20]} / {str(q['t'])[:20]}",
                                          detail=f"'{str(p['t'])[:20]}' and '{str(q['t'])[:20]}' share pixels at frame {f}",
                                          repair=_next_or_set(dev, r, {"seat": [0.5, 0.30 if (pb[1] + pb[3]) / 2 > 0.45 else 0.62]})))
        if con:
            m["contrast"] = con
        # bars
        for mk in marks:
            if owner(mk["id"], asks) != r["id"]:
                continue
            host = hosts.get(mk["underline_for"])
            lo, hi = mk["f"]
            empty = []
            for f in range(lo, hi, max((hi - lo) // 6, 1)):
                if float(A(mk.get("a", 1), f, lo)) <= 0.01:
                    continue
                rect = AR(mk.get("rect"), f, lo)
                hb = item_box(host, d["voices"], W, H, f) if host and host["f"][0] <= f < host["f"][1] else None
                shown = host is not None and (not (host["f"][0] <= f < host["f"][1]) or float(A(host.get("op", 1), f, host["f"][0])) > 0.01)
                if rect and (not shown or (hb and overlap(rect, hb) < 0.05 and (host["f"][0] <= f < host["f"][1]))):
                    empty.append(f)
            m["bar_empty_frames"] = len(empty)
            if empty:
                fails.append(dict(check="bar", frames=[empty[0], empty[-1] + 1],
                                  detail=f"the bar stands without its word on {len(empty)} sampled frames",
                                  repair=_next_or_set(dev, r, {"style": "under"})))
        # grids: each tile drawn once built
        if dev == "grid":
            tiles = [it for it in d["items"] if it.get("k") == "card" and owner(it["id"], asks) == r["id"]]
            if tiles:
                built = max(t["f"][0] for t in tiles) + 2
                f = min(max(built, a), b - 1)
                img = imgs.get(f) or sample_frames(film, [f]).get(f)
                blank = []
                if img is not None:
                    for t in tiles:
                        x, y = float(A(t.get("x", .5), f, t["f"][0])), float(A(t.get("y", .5), f, t["f"][0]))
                        s = float(A(t.get("s", 1), f, t["f"][0]))
                        w2, h2 = float(t.get("w", .5)) * s / 2, float(t.get("h", .5)) * s / 2
                        x0, x1 = int(max(x - w2, 0) * img.shape[1]), int(min(x + w2, 1) * img.shape[1])
                        y0, y1 = int(max(y - h2, 0) * img.shape[0]), int(min(y + h2, 1) * img.shape[0])
                        if x1 - x0 > 4 and y1 - y0 > 4 and float(img[y0:y1, x0:x1].std()) < 5.0:
                            blank.append(t["id"])
                m["grid_blank"] = blank
                ids = {t.get("pic") for t in tiles}
                if blank or len(ids) < len(tiles):
                    fails.append(dict(check="grid", frames=[f, f + 1],
                                      detail=f"{len(blank)} empty tile(s), {len(tiles) - len(ids)} repeated picture(s)",
                                      repair=_next_or_set(dev, r, {"tiles": max(len(ids), 2), "rows": 0, "cols": 0})))
        m["ok"] = not fails
        for x in fails:
            x.update(id=r["id"], dev=dev)
        failures += fails
        out.append(m)
    repairs = []
    for aid in dict.fromkeys(x["id"] for x in failures):
        mine = [x for x in failures if x["id"] == aid]
        # corrected parameters first: every fault of the device mended in one ask; its next device only when a fault
        # has no parameter that mends it
        sets = {}
        for x in mine:
            sets.update((x["repair"] or {}).get("set") or {})
        nxt = next((x["repair"]["dev"] for x in mine if (x["repair"] or {}).get("dev")), None)
        rep = {"dev": nxt} if nxt and any(not (x["repair"] or {}).get("set") for x in mine) else {"set": sets}
        repairs.append(dict(id=aid, dev=mine[0]["dev"], check=",".join(dict.fromkeys(x["check"] for x in mine)),
                            detail="; ".join(x["detail"] for x in mine[:3]), repair=rep))
    return {"devices": out, "failures": failures, "repairs": repairs,
            "measured": {"devices": len(out), "failing": len({x["id"] for x in failures}),
                         "by_check": {k: sum(1 for x in failures if x["check"] == k) for k in
                                      ("skin", "contrast", "bar", "grid", "frozen", "overlap")}}}


def _after_chroma(imgs, b, n):
    f = min(b + 3, n - 1)
    img = imgs.get(f)
    if img is None:
        return None
    fs = faces(img) or []
    got = [skin(img, box) for box in fs]
    got = [s["chroma"] for s in got if s]
    return max(got) if got else None


def _skin_repair(dev, imgs, want, ask_id, b):
    """A colour device keeps the face's own skin as its kept hue (the skin measured beside the span), the grey held for
    at most a third of it; any other device gives way to its next."""
    if dev in ("colour_bloom", "keep_hue"):
        for f in sorted(imgs, key=lambda q: abs(q - b)):
            fs = faces(imgs[f]) or []
            for box in fs:
                s = skin(imgs[f], box)
                if s and s["chroma"] > 2 * GREY_SKIN and s["blue"] < BLUE_SKIN:
                    return {"set": {"c": hexof(s["rgb"]), "hold": 0.3}}
        return {"set": {"hold": 0.3}}
    nxt = next_device(dev)
    return {"dev": nxt} if nxt else {"set": {}}


def _next_or_set(dev, row, params):
    if params:
        return {"set": params}
    nxt = next_device(dev, [t.get("dev") for t in row.get("tried") or []])
    return {"dev": nxt} if nxt else {"set": {}}


def apply_repairs(asks, repairs, rounds=0):
    """The asks with each repair applied: the same device with corrected parameters, or its next device. An ask the
    repairs name keeps its id and remembers what it was (``repaired``). Returns (asks, applied)."""
    by = {str(r["id"]): r for r in repairs or []}
    out, applied = [], []
    for k, a in enumerate(asks or []):
        aid = str(a.get("id") or f"d{k}")
        r = by.get(aid)
        if not r:
            out.append(a)
            continue
        a = dict(a, id=aid)
        rep = r.get("repair") or {}
        hist = list(a.get("repaired") or []) + [dict(check=r.get("check"), dev=a.get("dev"), detail=r.get("detail"), round=rounds)]
        if rep.get("dev"):
            a = dict(a, dev=rep["dev"], repaired=hist)
        else:
            sets = dict(rep.get("set") or {})
            if "f" in sets and not isinstance(a.get("f"), (list, tuple)):
                a["until"] = sets.pop("f")[1]
            if sets.get("style") == "under" and a.get("style") == "under":
                nxt = next_device(str(a.get("dev")))
                if nxt:
                    a = dict(a, dev=nxt, repaired=hist)
                    out.append(a)
                    applied.append(dict(id=aid, to=a["dev"]))
                    continue
            if isinstance(a.get("args"), dict):
                a = dict(a, args=dict(a["args"], **{k: v for k, v in sets.items() if k != "f"}))
                if "f" in sets:
                    a["f"] = sets["f"]
            else:
                a = dict(a, **sets)
            if not sets:                          # nothing to correct and no next device: the device stays as it is
                out.append(dict(a, repaired=hist))
                applied.append(dict(id=aid, kept=True))
                continue
            a["repaired"] = hist
        out.append(a)
        applied.append(dict(id=aid, to=a.get("dev"), set=rep.get("set")))
    return out, applied


def main(argv=None):
    ap = argparse.ArgumentParser(prog="scene.palette.verify")
    ap.add_argument("--film", required=True)
    ap.add_argument("--scene", required=True)
    ap.add_argument("--log", required=True)
    ap.add_argument("--out", required=True)
    ap.add_argument("--repair-l1", help="the scene's own asks (the l1 the devices are laid from): repaired in place")
    ap.add_argument("--round", type=int, default=0)
    a = ap.parse_args(argv)
    l1 = json.load(open(a.scene))
    log = json.load(open(a.log)) if os.path.exists(a.log) else (l1.get("device_log") or [])
    got = verify(a.film, l1, log)
    if a.repair_l1 and got["repairs"]:
        doc = json.load(open(a.repair_l1))
        asks, applied = apply_repairs(doc.get("devices") or [], got["repairs"], a.round)
        got["applied"] = applied
        if any(not x.get("kept") for x in applied):
            doc["devices"] = asks
            with open(a.repair_l1 + ".part", "w", encoding="utf-8") as f:
                json.dump(doc, f, ensure_ascii=False)
            os.replace(a.repair_l1 + ".part", a.repair_l1)
    with open(a.out + ".part", "w", encoding="utf-8") as f:
        json.dump(got, f, indent=1)
    os.replace(a.out + ".part", a.out)
    print(json.dumps(got["measured"]))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
