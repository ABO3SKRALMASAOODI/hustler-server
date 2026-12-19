"""Workflow 1's films: a podcast moment as a film of what is said, on this week's engines, in one of four styles.

The speaker's take is the spine and the sound. Over the sentences that name real people, companies, places and
events the picture goes to real footage and photographs of them (worker/footage, Commons), a new one about every
second, then back to him; the payoff is his face. Captions ink word by word at one seat from the opening word; the words that carry the story land large on the words that say them; a named thing is
labelled once. Sentences about the past are drawn in black and white (a finish by section, never film-wide, except
in the style whose whole idea it is). Then the engines: the judge's pace and moves (scene.pace), one look solved on
the film's own pictures (scene.looks), a soft first frame on one new picture in three, and the references' sounds on
what lands (score.sound). The film's music is laid after the render by the shell.

What differs between the styles is how a found picture is shown and the film's type and colour:

  footage-cut    the picture fills the phone, in colour; yellow accent, heavy grotesk display words
  archive-reel   the picture fills the phone in black and white with heavy grain, a projector flash into each run;
                 cream serif italic display words
  window         a photograph or document plays in a framed window over itself out of focus (three layers); cyan
                 accent, condensed capitals
  prints         photographs and documents land as tilted prints on the picture's own dark, out-of-focus ground;
                 orange accent, high-contrast serif

Moving footage fills the phone in every style (owner's rating, 16 Nov 2026: cutaways as small windows over a blurred
fill are the defect; the references cut real footage full bleed). A wide clip is cover-cropped round the subject the
look placed (its x) and its people. Footage is fetched and cut at the phone's full size in every style (FOOTAGE_FRAME;
19 Nov: the window and prints styles asked for their card size, so every 16:9 clip arrived 1080x608 and fell into a
window card), and a clip still too small to fill the phone within 3x is brought up first with a detail-keeping scaler
(fill_size), never shown as a window.

No model is read here. Which words are displayed, which sentences speak of the past and which years the story
speaks from are handed in by the caller (wf1_short.py: a model that read the sentences).
"""
import json
import os
import sys

HERE = os.path.dirname(os.path.realpath(__file__))        # through the Claude skill link to the plugin itself
SKILLS = os.path.dirname(os.path.dirname(HERE))
for _p in (os.path.join(SKILLS, "_shell"), os.path.join(SKILLS, "valmera-stories")):
    if _p not in sys.path:
        sys.path.insert(0, _p)
import film as F  # noqa: E402

FPS, W, H, LEAD_F = F.FPS, F.W, F.H, F.LEAD_F
CAPTION_CONTRACT = 15        # 26 Nov: research pages left the reading intervals; captions yield only to laid copy
Clock, r4, smooth = F.Clock, F.r4, F.smooth

WALL = "YouTube is refusing this Mac as a bot"       # the words a short stops with when its footage could not be fetched for that reason
# The film's Director (_shell/director.py) chooses its devices moment by moment from the whole palette (worker/scene/palette,
# the alien bank included): no device is banned or gated here (owner, 20 Nov 2026: maximum creativity in the edits).
# A style is a starting palette (type and colour identity); the Director's sections choose layout, surface and pace.
LAYOUT_AS = {"bleed": "bleed", "window": "window", "prints": "prints", "collage": "prints", "grid": "window", "split": "bleed",
             "type": "bleed"}      # a layout another lane has not built yet is drawn on its nearest built one

STYLES = {
    "footage-cut": dict(
        name="Footage Cut", layout="bleed", footage=(1080, 1920), look="podcast_low", ink="#F4EFE6", accent="#F2C14E",
        dsp=dict(font="InterDisplay-Black.ttf", px=128, track=-2), upper=True, grain=0.014, vignette=0.34,
        mono="past", flash="turn", aim_s=0.8, share=0.8, cap_y=0.615),
    "archive-reel": dict(
        name="Archive Reel", layout="bleed", footage=(1080, 1920), look="podcast_low", ink="#F2EDE4", accent="#E9D8A6",
        dsp=dict(font="DMSerifDisplay-Italic.ttf", px=140, track=0), upper=False, grain=0.055, vignette=0.44,
        mono="all", flash="runs", aim_s=1.0, share=0.78, cap_y=0.615),
    "window": dict(
        name="Window", layout="window", footage=(1080, 810), look="podcast_low", ink="#F4F6F8", accent="#7FE3FF",
        dsp=dict(font="Anton-Regular.ttf", px=150, track=1), upper=True, grain=0.012, vignette=0.36,
        mono="past", flash="turn", aim_s=1.0, share=0.74, cap_y=0.665),
    "prints": dict(
        name="Prints", layout="prints", footage=(1080, 1080), look="podcast_low", ink="#F6F1E7", accent="#FF7A3D",
        dsp=dict(font="PlayfairDisplay-Black.ttf", px=124, track=-1), upper=False, grain=0.03, vignette=0.38,
        mono="past", flash="turn", aim_s=0.95, share=0.76, cap_y=0.675),
}
ORDER = ["footage-cut", "window", "archive-reel", "prints"]
# The size every style asks the footage engine for: moving footage fills the phone in every style, so a clip keeps its
# source's own pixels up to the phone's long side (a 1280x720 source stays 1280x720 and fills the phone at 2.67x). A
# style's own `footage` size was its card's: asked of the engine it capped a 16:9 source at 1080x608 (3.16x, a window).
FOOTAGE_FRAME = (W, H)

WINDOW_BOX = (0.04, 0.205, 0.96, 0.593)        # four by three, the width of the phone, between the mark and the caption seat
VIEWER_LINE_F = 3 * FPS                        # an authored viewer line: a short annotation over the live picture
PRINT_W = 0.62                                 # a square print, 670 px: small enough that the one under it shows
PRINT_ROT = (-2.6, 1.9, -1.2, 2.4)
PRINT_AT = ((0.36, 0.392), (0.64, 0.452), (0.385, 0.458), (0.615, 0.388))      # where prints land, in turn (frame fractions)
# The take moves like an editor (19 Nov rating: 17-22 s on one angle, 4-7% eases counted as cuts, the hook on a
# listener). Each stretch is framed on the person speaking it; the payoff is a punch-in to a close-up; a motivated
# move on the take is a new framing of its own (12% or more, pace.distinct; the judge zooms 5.3-12.4% inside a
# half-second shot, metromedia teardown section 8, and holds a framing far shorter than a take does), with a slow
# drift between moves.
TAKE_FACE_H = 0.30       # the speaker's face, a share of the frame's height, on his medium framing (references 0.29-0.38)
PUNCH_FACE_H = 0.40      # the payoff's punch-in: a close-up, a third tighter than the medium (a distinct framing, >12%)
TAKE_UP = 3.0            # the take may be pushed to the taste ceiling (TASTE 4.2: never past 3x)
PUNCH_STEP = 1.3         # the punch-in is at least this much tighter than the medium, inside the take's own pixels
TIGHT_FACE_H = 0.50      # a bare stretch's framing change once the close-up did not read as a cut (wf1_hold_fill level 2)
TAKE_EASE = (0.12, 0.20)  # a motivated move on the take: 12-20% in or out
TAKE_DRIFT = 0.01        # between moves the take keeps a slow push
BREATH_F = 27            # the programme holds 0.9 s after the last word (the clip keeps 1 s): the end card joins after it
BED = dict(lift=0, gamma=1.0, gain=0.34, sat=0.6, contrast=1, temp=0, tint=0)
DIM = dict(lift=0, gamma=1.0, gain=0.46, sat=0.8, contrast=1, temp=0, tint=0)


def _director():
    """_shell/director.py under a name of its own: the worker has a director.py too (the customer's Director)."""
    import importlib.util
    name = "valmera_shell_director"
    if name not in sys.modules:
        spec = importlib.util.spec_from_file_location(name, os.path.join(SKILLS, "_shell", "director.py"))
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        spec.loader.exec_module(mod)
    return sys.modules[name]


def seat_luma(rec, kind, y0, y1):
    """The tone of a picture under the caption seat when it fills the phone (0 black, 1 white): the median of its
    middle band, on the clip's middle frame or the photograph, cut to the phone's shape. 0 when it cannot be read."""
    try:
        import numpy as np
        from PIL import Image
        with Image.open(rec.get("still") if kind == "clip" else rec["path"]) as im:
            g = np.asarray(im.convert("L").resize((270, max(int(270 * im.size[1] / im.size[0]), 2))), dtype=np.float32) / 255.0
        h, w = g.shape
        cw = min(w, max(int(h * W / H), 2))
        g = g[:, (w - cw) // 2:(w - cw) // 2 + cw]
        band = g[int(y0 * h):max(int(y1 * h), int(y0 * h) + 1), int(0.2 * cw):int(0.8 * cw)]
        return float(np.median(band)) if band.size else 0.0
    except Exception:  # noqa: BLE001
        return 0.0


def ink_by_ground(items, voices, bright):
    """Type that stands on a bright picture stays readable for as long as that picture is up (white on a white page
    does not read): every caption and display word is cut at the bright spans. A display word's part there takes dark
    ink, a light edge and the dark-ink voice; a caption keeps the film's one caption ink and size and stands on a dark
    plate there (17 Dec rating: film 14's captions switched between white, cyan and black, and film 13's went near-black
    on dark grey). Returns the items."""
    if not bright:
        return items
    voices.setdefault("capd", dict(voices["cap"], shadow={"a": 0.0, "blur": 0.0}))
    out = []
    for it in items:
        if it.get("k") != "word" or it.get("role") not in ("cap", "big") or it.get("fact_type"):
            out.append(it)
            continue
        a, b = it["f"]
        cuts = sorted({a, b, *[f for s0, s1 in bright for f in (s0, s1) if a < f < b]})
        if len(cuts) == 2 and not any(s0 <= a < s1 for s0, s1 in bright):
            out.append(it)
            continue
        for k, (fa, fb) in enumerate(zip(cuts, cuts[1:])):
            n = dict(it, f=[fa, fb])
            if k:
                n["id"] = f"{it['id']}g{k}"
            for key in ("x", "y", "op", "blur", "s", "grow"):
                if isinstance(it.get(key), list):
                    n[key] = it[key][fa - a:fb - a] or it[key][-1:]
            if any(s0 <= fa < s1 for s0, s1 in bright) and it.get("role") == "cap":
                n["backplate"] = DARK_INK
            elif any(s0 <= fa < s1 for s0, s1 in bright):
                n["ink"] = "#0B0A09"
                n["stroke"] = dict(w=float((it.get("stroke") or {}).get("w", 1.6)), c="#F6F1E7")
                if it["v"] in voices:
                    voices.setdefault(it["v"] + "d", dict(voices[it["v"]], shadow={"a": 0.0, "blur": 0.0}))
                    n["v"] = it["v"] + "d"
            out.append(n)
    return out


def _lin(v):
    """sRGB channel (0..1) to linear light."""
    return v / 12.92 if v <= 0.04045 else ((v + 0.055) / 1.055) ** 2.4


def rel_lum(hex_or_luma):
    """Relative luminance (WCAG) of a hex colour, or of a measured grey level 0..1 (seat_luma's median)."""
    if isinstance(hex_or_luma, (int, float)):
        return _lin(min(max(float(hex_or_luma), 0.0), 1.0))
    h = str(hex_or_luma).lstrip("#")
    r, g, b = (int(h[k:k + 2], 16) / 255.0 for k in (0, 2, 4))
    return 0.2126 * _lin(r) + 0.7152 * _lin(g) + 0.0722 * _lin(b)


def contrast(a, b):
    la, lb = rel_lum(a), rel_lum(b)
    return (max(la, lb) + 0.05) / (min(la, lb) + 0.05)


DARK_INK = "#0B0A09"
HOLD_CARD_GROUND = "#14171B"   # a bare stretch's type card: the dark ground the film's own pages use
HOLD_CARD_Y = 0.40             # its lines stand centred here, clear above the caption seat
INK_MIN = 3.0                 # the contrast a display word's ink keeps with the ground measured under it (large type)


def caption_plate(ground, ink):
    if contrast(ground, ink) < 4.5:
        return max((DARK_INK, "#FFFFFF"), key=lambda colour: contrast(colour, ink))


def contrast_ink(ground, prefer, others):
    """The ink a display word takes on the ground measured under it: the designed ink while it holds INK_MIN against
    that ground, else whichever of the style's inks and dark ink reads best there. (ink, stroke colour)."""
    if contrast(prefer, ground) >= INK_MIN:
        ink = prefer
    else:
        ink = max([prefer, *others, DARK_INK], key=lambda c: contrast(c, ground))
    return ink, ("#F6F1E7" if rel_lum(ink) < 0.18 else DARK_INK)


CAP_PX = 58                   # the caption voice's size: a display word is set at least DISPLAY_MIN times it
DISPLAY_MIN = 1.6
DISPLAY_W = 2 * (F.RAIL_X - 0.5) - 0.004   # the widest a centred display line stands: clear of the platform's right rail
DISPLAY_MOST = 4              # display words a film sets at most: the first that fit, from the direction's ranked list
ROLE_SCALE = {"figure": 1.45, "payoff": 1.35, "contrast": 1.3, "turn": 1.25, "hook": 1.25, "name": 1.2}


def display_rows(ruler, voice, text, key=None, role="hook"):
    """How a display word is typeset by its role: [(text, px)], top line first. One line when the whole string stands
    at DISPLAY_MIN times the caption or more inside DISPLAY_W of the width (up to the role's size); else a two-size
    stack: the key word (the one the direction named, else the longest) large on its own line, the words said
    before it above and after it below at about half its size. Measured on the renderer's shaped glyphs."""
    ruler.voices["_fit"] = dict(voice)
    try:
        return _rows(ruler, voice, text, key, role)
    finally:
        ruler.voices.pop("_fit", None)                 # a measuring voice, never one of the scene's


def _rows(ruler, voice, text, key, role):
    floor = DISPLAY_MIN * CAP_PX
    top = float(voice["px"]) * ROLE_SCALE.get(role, 1.25)

    def fit(t, cap):
        return min(cap, ruler.fit_px("_fit", t, DISPLAY_W * W, cap))
    words = text.split()
    whole = fit(text, top)
    if whole >= floor or len(words) == 1:
        return [(text, max(whole, min(floor, fit(text, 10 ** 4))))]
    k = next((i for i, w in enumerate(words) if key and w.strip(",.!?;:").casefold() == str(key).strip(",.!?;:").casefold()), None)
    if k is None:
        k = max(range(len(words)), key=lambda i: len(words[i]))
    big = fit(words[k], top)
    small = max(CAP_PX * 1.05, 0.5 * big)
    rows = []
    if k:
        before = " ".join(words[:k])
        rows.append((before, fit(before, small)))
    rows.append((words[k], big))
    if k + 1 < len(words):
        after = " ".join(words[k + 1:])
        rows.append((after, fit(after, small)))
    return rows


def frame_stats(path, side=160):
    """(L50, chroma, red-blue, green-magenta) of a picture's mid-tones, gamma-encoded 0..1; None when unreadable."""
    try:
        import numpy as np
        from PIL import Image
        with Image.open(path) as im:
            a = np.asarray(im.convert("RGB").resize((side, max(int(side * im.size[1] / im.size[0]), 2))), dtype=np.float32) / 255.0
    except Exception:  # noqa: BLE001
        return None
    px = a.reshape(-1, 3)
    y = px @ np.array([0.2126, 0.7152, 0.0722], np.float32)
    mid = px[(y > 0.12) & (y < 0.9)]
    if len(mid) < 50:
        mid = px
    return (float(np.median(y)), float(np.mean(mid.max(axis=1) - mid.min(axis=1))),
            float(np.mean(mid[:, 0] - mid[:, 2])), float(np.mean(mid[:, 1] - 0.5 * (mid[:, 0] + mid[:, 2]))))


def clip_balance(take_still, path, amount=0.6):
    """The grade that brings a cut-in picture part of the way (`amount`) to the take it cuts against, measured on the
    two pictures (exposure by the median, saturation by the mid-tones' chroma, white balance by their red-blue and
    green-magenta means): the engine's grade (gain multiplies, temp adds to red and takes from blue, tint adds green).
    None when either cannot be read."""
    a, b = frame_stats(take_still) if take_still else None, frame_stats(path) if path else None
    if not a or not b:
        return None

    def clamp(v, lo, hi):
        return round(min(max(v, lo), hi), 4)
    # exposure only a little (a cutaway may be brighter than a dim room; the film's look solves exposure for all of it),
    # colour more: white balance and saturation are what make a cool clip jump against a warm take
    gain = clamp((max(a[0], 0.02) / max(b[0], 0.02)) ** (0.5 * amount), 0.85, 1.15)
    sat = clamp((max(a[1], 0.01) / max(b[1], 0.01)) ** amount, 0.75, 1.25)
    temp = clamp(amount * (a[2] - b[2]) / 2.0, -0.03, 0.03)
    tint = clamp(amount * (a[3] - b[3]), -0.03, 0.03)
    return dict(lift=0, gamma=1.0, gain=gain, sat=sat, contrast=1, temp=temp, tint=tint)


TAKE_PAST = dict(lift=0, gamma=1.0, gain=0.97, sat=0.32, contrast=1.08, temp=0, tint=0)     # the take while he tells of the past


def section_spans(segs, seg_f, f_stop, min_f=36):
    """The frames of runs of consecutive sentences in `segs`: [(f0, f1)], each at least min_f long."""
    out = []
    for i in sorted(segs):
        if not (0 <= i < len(seg_f)):
            continue
        a = max(seg_f[i] - 1, 0)
        b = (seg_f[i + 1] - 1) if i + 1 < len(seg_f) else f_stop
        if out and abs(out[-1][1] - a) <= 2:
            out[-1][1] = b
        else:
            out.append([a, b])
    return [(a, b) for a, b in out if b - a >= min_f]


def inside(items, f_end):
    """Nothing outlives the film: an item that would run past the last frame ends on it (its per-frame values cut
    with it), and one that would start on or after it is left out. A clip cut close to its last word has no tail."""
    out = []
    for it in items:
        a, b = int(it["f"][0]), int(it["f"][1])
        if a >= f_end or b <= a:
            continue
        if b > f_end:
            it = dict(it, f=[a, f_end])
            for key, v in list(it.items()):
                per_frame = key in ("x", "y", "s", "rot", "op", "blur", "grow", "a", "th", "t", "dim") or (key in ("crop", "rect") and v and isinstance(v[0], list))
                if per_frame and isinstance(v, list) and len(v) == b - a:
                    it[key] = v[:f_end - a]
        out.append(it)
    return out


def fill_gaps(ins, footage, pics, script, seg_f, f_first, f_last, stress, gap_s=5.0, hold_s=1.2, rest_s=2.0, key_f=None):
    """A stretch of the take longer than gap_s with no picture over it is a held framing. It takes the pictures the
    film found and has not shown (clips first, those found for the nearest sentence first), one about every three
    seconds, each landing on the voice's stress, with the take between them. Nothing is shown twice: when the film
    has no picture to spare the take stays, eased by the pacing driver. Returns the cutaways, in order.
    key_f ({footage key: frame}): footage keyed by coverage window, not sentence; spares are then ordered by how near
    their window's frame is to the stretch."""
    shown = {x[4]["path"] for x in ins}
    if key_f is None:
        spare = [(i, "clip", c.get("subject"), c) for i, lst in footage.items() for c in lst if c["path"] not in shown]
    else:
        spare = [(key_f.get(i, 0), "clip", c.get("subject"), c) for i, lst in footage.items() for c in lst if c["path"] not in shown]
    for n, lst in pics.items():
        lines = [i for i, s in enumerate(script["segments"]) if n in (s.get("pictures") or [])] or [0]
        at = lines[0] if key_f is None else seg_f[min(lines[0], len(seg_f) - 1)] if seg_f else 0
        spare += [(at, "photo", n, r) for r in lst if r["path"] not in shown]
    if not spare:
        return ins
    hold, rest, out = int(hold_s * FPS), int(rest_s * FPS), list(ins)
    edges = [f_first] + [f for x in sorted(ins) for f in (x[0], x[1])] + [f_last]
    for a, b in zip(edges[0::2], edges[1::2]):
        if b - a <= gap_s * FPS:
            continue
        seg = max([i for i in range(len(seg_f)) if seg_f[i] <= (a + b) // 2] or [0]) if key_f is None else (a + b) // 2
        pos = a + rest
        while spare and b - pos >= hold + rest:
            spare.sort(key=lambda r: (abs(r[0] - seg), r[1] != "clip"))
            i, kind, name, rec = spare.pop(0)
            if rec["path"] in shown:                     # one picture pooled under two windows is still one picture
                continue
            near = [(st, -f) for f, st in stress if pos - 5 <= f <= pos + 8]
            f0 = -max(near)[1] if near else pos
            n = min(hold, int(float(rec["seconds"]) * FPS) - 1) if kind == "clip" else hold
            if n < 16:
                continue
            if kind == "clip":
                t0 = max((float(rec["seconds"]) - n / FPS) / 2, 0.0)
                rec = dict(rec, src=[round(t0, 3), round(t0 + n / FPS, 3)])
            out.append([f0, f0 + n, kind, name, rec])
            shown.add(rec["path"])
            pos = f0 + n + rest + hold // 2
    return sorted(out, key=lambda x: x[0])


FILL_GAP_S = 3.0          # no stretch of the take over about this long without a picture, when the film has one to spare


def fill_holes(ins, coverage, footage, pics, script, seg_f, f_first, f_last, stress, checker, rejected=(), composed_stills=(), rounds=3,
               originals=None, cut_dir=None, ffmpeg=None):
    """Fill long holds inside a planned clause using its own spare clips or source stills."""
    from wf1_coverage import shared_candidates, same_picture, fresh_interval, camera_remainder, alternate_views
    pool = shared_candidates(coverage, footage)
    for block in coverage.get("blocked_sources", []):
        i = block["window"]
        pool[i] = [r for r in pool.get(i, []) if (r.get("source") or {}).get("url") != block["source"]]
    report = dict(proposed=0, accepted=0, rejected=0, fresh=0, spend=[], placements=[])
    taken = {}
    for clips in list(pool.values()) + [[x[4] for x in ins]]:
        for clip in clips:
            url = (clip.get("source") or {}).get("url")
            if url and clip.get("time_range"):
                taken.setdefault(url, []).append(tuple(clip["time_range"]))
    for i, window in enumerate(coverage["windows"]):
        if window.get('on_take') or window.get('publisher_camera') or camera_remainder(window):
            continue
        if window.get("single_action") and any(r[2]=="clip" and r[4].get("window")==i for r in ins):
            continue
        a = max(f_first, round(window["t0"] * FPS) + LEAD_F)
        b = min(f_last, round(window["t1"] * FPS) + LEAD_F)
        if b - a <= FILL_GAP_S * FPS:
            continue
        skip = set(rejected)
        names = [window["name"], *(window.get("subjects") or [])]
        for _ in range(rounds):
            local = [r for r in ins if r[0] < b and a < r[1]]
            edges = [a] + [f for row in local for f in row[:2]] + [b]
            stride = round(2.6 * FPS)
            slots = sum(1 + (end - start - round(2.8 * FPS)) // stride
                        for start, end in zip(edges[::2], edges[1::2]) if end - start > FILL_GAP_S * FPS)
            if not slots:
                break
            def unused(rec):
                return rec["path"] not in skip and not any(same_picture(rec, r[4]) for r in ins)
            clips = [c for c in pool[i] if unused(c)]
            alternates = alternate_views(window, {r["path"] for name in names for r in pics.get(name, []) if r["path"] not in skip})
            photos = {name: [r for r in pics.get(name, []) if unused(r) and r["path"] not in alternates] for name in names}
            available = [("clip", c.get("subject"), c) for c in pool[i] if c["path"] not in skip]
            for _ in range(slots - len(clips) - sum(map(len, photos.values()))):
                fresh = fresh_interval(available, taken, originals, cut_dir, 1.2 + 2 / FPS, ffmpeg, skip=skip)
                if not fresh:
                    break
                clips.append(fresh[0][2])
                report["fresh"] += 1
            filled = fill_gaps(local, {i: clips}, photos, script, seg_f, a, b, stress,
                               gap_s=FILL_GAP_S, hold_s=1.2, rest_s=0.8, key_f={i: (a+b)//2})
            new = [r for r in filled if r not in local]
            if not new:
                break
            for r in new:
                r[4] = dict(r[4], window=i, gap_fill=True, illustration=window["must_show"],
                            claim=window.get("claim"), example=window.get("example"), clause=window.get("say"), clause_t=[window["t0"], window["t1"]])
            accepted, result = checker(new)
            for row in accepted:
                if row[4]["path"] in composed_stills:
                    row[4]["verified_motion"] = False
            report["proposed"] += len(new)
            report["accepted"] += len(accepted)
            report["rejected"] += len(new) - len(accepted)
            report["spend"].extend(result.get("spend") or [])
            report["placements"].extend(result.get("placements") or [])
            ins = sorted([*ins, *accepted], key=lambda r: r[0])
            skip.update(r[4]["path"] for r in new)
            if len(new) == len(accepted):
                break
    return ins, report


STRETCH_S = 4.0           # a stretch of the take this long outside every planned window takes a spare picture that fits it


def fill_stretches(ins, coverage, footage, pics, script, seg_f, f_first, f_last, stress, checker, rejected=(), composed_stills=()):
    """(Ported from the coherence line, 0e8674e2b, for the 17 Dec rating's empty supply.) Long stretches of the take
    that no planned window covers take the film's spare pictures, each checked on the
    words actually under it (coherence round 4: Ghodsi 14 held one framing 19 s and the three films showed a picture
    on 13-25% of their seconds, while found pictures sat unused: the planner had given those lines no window, and
    fill_holes fills only inside windows). Spares are offered nearest-window first; the placement check reads the
    picture against the stretch's own words, so a picture that does not fit them is not placed. (ins, report)."""
    from wf1_coverage import shared_candidates, same_picture
    report = dict(proposed=0, accepted=0, rejected=0, spend=[], placements=[])
    windows = coverage.get("windows") or []
    pool = shared_candidates(coverage, footage)
    skip = set(rejected)
    unused = lambda r: r["path"] not in skip and not any(same_picture(r, x[4]) for x in ins)
    clips = {i: [c for c in lst if unused(c) and c.get("seconds")] for i, lst in pool.items()}
    photos = {n: [r for r in lst if unused(r)] for n, lst in pics.items()}
    if not any(clips.values()) and not any(photos.values()):
        return ins, report
    key_f = {i: (round(w["t0"] * FPS) + round(w["t1"] * FPS)) // 2 + LEAD_F for i, w in enumerate(windows)}
    # placed pictures and planned windows (their own holes are fill_holes' to fill) are covered; the rest is bare take
    spans = sorted([[r[0], r[1]] for r in ins] + [[max(f_first, round(w["t0"] * FPS) + LEAD_F),
                                                    min(f_last, round(w["t1"] * FPS) + LEAD_F)] for w in windows])
    merged = []
    for a, b in spans:
        if b <= a:
            continue
        if merged and a <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    blocks = [[a, b, "covered", None, {"path": f"covered:{k}"}] for k, (a, b) in enumerate(merged)]
    filled = fill_gaps(blocks, clips, photos, script, seg_f, f_first, f_last, stress,
                       gap_s=STRETCH_S, hold_s=1.4, rest_s=1.0, key_f=key_f)
    new = [r for r in filled if r[2] != "covered"]
    if not new:
        return ins, report
    for r in new:
        r[4] = dict(r[4], window=None, gap_fill=True, stretch_fill=True, clause=None, clause_t=None, illustration=None,
                    claim=None, example=None)
    accepted, result = checker(new)
    for row in accepted:
        if row[4]["path"] in composed_stills:
            row[4]["verified_motion"] = False
    report.update(proposed=len(new), accepted=len(accepted), rejected=len(new) - len(accepted),
                  spend=list(result.get("spend") or []), placements=list(result.get("placements") or []))
    return sorted([*ins, *accepted], key=lambda r: r[0]), report


def clip_cover_up(rec):
    """The upscale a clip needs to fill the phone (cover): its height or its width onto the frame's, whichever binds."""
    pw, ph = float(rec.get("w") or W), float(rec.get("h") or H)
    return max(W / max(pw, 1.0), H / max(ph, 1.0))


def fill_size(rec, work, ffmpeg):
    """A clip too small to fill the phone within F.MAX_UP (a 360p or 480p source) is brought up once to fill it at 1x
    with a detail-keeping scaler (lanczos and a light unsharp mask, into <work>/filled) instead of being shown as a
    window card over its own blur (round 1, 19 Nov: every clip of four films sat in that card). Returns the filled copy's
    record (its faces and x are fractions and stand), or the record as it is when it already fills within MAX_UP,
    cannot be read, or the scale fails: then the driver fills the phone past 3x for that clip (clip_meta)."""
    import hashlib
    from placement_check import file_digest
    import math
    import subprocess
    up = clip_cover_up(rec)
    path = str(rec.get("path") or "")
    if up <= F.MAX_UP or not work or not ffmpeg or not rec.get("w") or not rec.get("h") or not os.path.isfile(path):
        return rec
    w2 = int(math.ceil(float(rec["w"]) * up / 2) * 2)
    h2 = int(math.ceil(float(rec["h"]) * up / 2) * 2)
    out_dir = os.path.join(work, "filled")
    dst = os.path.join(out_dir, hashlib.sha256(json.dumps([file_digest(path), w2, h2]).encode()).hexdigest()[:16] + ".mp4")
    if not os.path.exists(dst):
        os.makedirs(out_dir, exist_ok=True)
        r = subprocess.run([ffmpeg, "-hide_banner", "-loglevel", "error", "-i", path, "-vf",
                            f"scale={w2}:{h2}:flags=lanczos,unsharp=5:5:0.6:5:5:0.0,setsar=1,format=yuv420p", "-an",
                            "-c:v", "libx264", "-crf", "16", "-preset", "fast", "-movflags", "+faststart", "-y",
                            dst + ".part.mp4"], capture_output=True, text=True, timeout=600)
        if r.returncode != 0 or not os.path.exists(dst + ".part.mp4"):
            return rec
        os.replace(dst + ".part.mp4", dst)
    return dict(rec, path=dst, w=w2, h=h2, upscaled_from=dict(path=path, w=int(rec["w"]), h=int(rec["h"]), up=round(up, 3)))


def archive_credit(rec, credits):
    # A fresh interval and an upscale keep the original source's editorial credit.
    for path in (rec.get("document_origin"), rec.get("path"), (rec.get("upscaled_from") or {}).get("path")):
        if path in credits:
            return credits[path]
    url = (rec.get("source") or {}).get("url")
    matches = [c for c in credits.values() if url and c.get("source", {}).get("url") == url]
    return matches[0] if matches and all(c == matches[0] for c in matches) else {}


def archive_event(rec):
    """A short dated event credit quoted verbatim from the publisher's title."""
    if not (rec.get("faces") or rec.get("attribution")):
        return ""
    source=rec.get("source") or {}
    if not source.get("url") or not source.get("channel"):
        return ""
    title=(source.get("title") or "").strip()
    tail=title.rpartition("(")[2][:-1] if title.endswith(")") and "(" in title else title
    for sep in (" — ", " – ", " - "):
        tail=tail.rsplit(sep,1)[-1].strip()
    # A calendar-only title suffix can be a release date and does not identify the recorded event.
    import datetime
    for fmt in ("%B %Y","%b %Y","%Y"):
        try:
            datetime.datetime.strptime(tail,fmt)
        except ValueError:
            continue
        return ""
    # This reads a literal date from a citation; it does not date events from upload time.
    if len(tail)<=44 and any(word.isdecimal() and len(word)==4 and 1800<=int(word)<=2199 for word in tail.split()):
        return tail
    return ""


def clipped_source_ink(rec):
    """Would the phone crop slice through measured lettering on an attributed source?"""
    if not rec.get("attribution") or not rec.get("still"):
        return []
    import cv2
    from footage import overlay
    image = cv2.imread(rec["still"])
    if image is None:
        return []
    height, width = image.shape[:2]
    span = (W / H) / (width / height)
    if span >= 1:
        return []
    centre = .5 if rec.get("x") is None else float(rec["x"])
    left = max(0., min(1. - span, centre - span / 2))
    preview = cv2.resize(image, (overlay.WIDTH, round(height * overlay.WIDTH / width)))
    _, boxes = overlay.lines(preview)
    return boxes if any(x0 < left - .008 or x1 > left + span + .008 for x0, _, x1, _ in boxes) else []


def clip_meta(rec):
    """What the pacing driver needs to frame a clip full bleed: its size, its faces, where the look placed its subject
    (x, the vertical crop centred there) and how far it may be pushed in. A clip already at the frame's shape keeps
    the earlier limits (no push into a face at the references' size); a wide clip may come in 12% past its cover. A
    clip the composed review found cut through a face or missing its subject (rec['reframe']) is framed again: on its
    biggest face, else on its subject, never pushed past its cover."""
    fm = F.face_meta(rec)
    up = clip_cover_up(rec)
    big_face = any(f[3] >= 0.24 for f in fm)
    reframe = bool(rec.get("reframe"))
    m = dict(pw=int(rec.get("w") or W), ph=int(rec.get("h") or H), faces=fm,
             max_up=round(max(1.0, up) * (1.0 if big_face or reframe else 1.12), 3))
    if reframe and fm:
        big = max(fm, key=lambda f: f[2] * f[3])
        m["focus"] = (min(max(big[0] + big[2] / 2, 0.0), 1.0), min(max(big[4], 0.0), 1.0))      # its eyes
    elif rec.get("x") is not None and not fm:
        try:
            m["focus"] = (min(max(float(rec["x"]), 0.0), 1.0), 0.45)
        except (TypeError, ValueError):
            pass
    return m


def _runs(ins):
    """Cutaways that follow each other without the take between them, as lists of indexes."""
    out = []
    for k, x in enumerate(ins):
        if out and ins[out[-1][-1]][1] == x[0] and ins[out[-1][-1]][4].get("window") == x[4].get("window"):
            out[-1].append(k)
        else:
            out.append([k])
    return out


def heal_base(l1):
    """Every frame of the film shows exactly one base picture, the renderer's own rule (scene.plan.eligible). A gap
    holds the picture before it (or the one after, at the film's start) and an overlap gives the frame to the later
    shot, so a frame lost at a boundary or a shot a repair dropped never loses the short (19 Nov m12 stopped in
    render on "1 frames without exactly one base picture"). Per-frame values keep their own frames. Returns what it
    changed: [{"id", "f": [old], "to": [new]}]."""
    dur = int(l1["dur_f"])
    shots = sorted((it for it in l1["items"] if it.get("k") == "shot"), key=lambda it: (int(it["f"][0]), int(it["f"][1])))
    if not shots:
        return []
    changed = []

    def refit(it, a, b):
        a0, b0 = int(it["f"][0]), int(it["f"][1])
        if (a, b) == (a0, b0):
            return
        for k, v in list(it.items()):
            if k != "f" and isinstance(v, list) and len(v) == b0 - a0 and b0 - a0 > 2:
                head = v[max(a - a0, 0):b - a0] if a >= a0 else [v[0]] * (a0 - a) + v[:b - a0]
                it[k] = head + [head[-1]] * (b - a - len(head)) if head else v
        changed.append(dict(id=it.get("id"), f=[a0, b0], to=[a, b]))
        it["f"] = [a, b]

    out = []
    for it in shots:                                   # an overlap: the frames go to the later shot
        a, b = int(it["f"][0]), min(int(it["f"][1]), dur)
        if out and a < int(out[-1]["f"][1]):
            prev = out[-1]
            if a <= int(prev["f"][0]):                 # the later shot covers the earlier one whole: the earlier one keeps
                a = int(prev["f"][1])                  # its frames and the later one starts after it
            else:
                refit(prev, int(prev["f"][0]), a)
        if b <= a:
            continue
        refit(it, a, b)
        out.append(it)
    keep = {id(it) for it in out}
    gone = [it for it in shots if id(it) not in keep]
    if gone:
        changed += [dict(id=it.get("id"), f=list(it["f"]), to=None) for it in gone]
        l1["items"] = [it for it in l1["items"] if not (it.get("k") == "shot" and id(it) not in keep)]
    if int(out[0]["f"][0]) > 0:                        # the film's start: the first picture is held from frame 0
        refit(out[0], 0, int(out[0]["f"][1]))
    for prev, nxt in zip(out, out[1:]):                # a gap: the picture before it is held
        if int(prev["f"][1]) < int(nxt["f"][0]):
            refit(prev, int(prev["f"][0]), int(nxt["f"][0]))
    if int(out[-1]["f"][1]) < dur:
        refit(out[-1], int(out[-1]["f"][0]), dur)
    return changed


def follow_seat(flash, shifts):
    """A shade flash moved with the caption pages it lies under: [(first frame of a page, its shift)], in order.
    One shift moves it whole; pages at different heights cut it at their first frames."""
    def shift_at(f):
        return next((sh for a, sh in reversed(shifts) if a <= f), shifts[0][1])
    fa, fb = flash["f"]
    cuts = [fa] + [a for a, _ in shifts if fa < a < fb] + [fb]
    out = []
    for a, b in zip(cuts, cuts[1:]):
        sh = shift_at(a)
        if out and abs(out[-1][2] - sh) < 1e-9:
            out[-1][1] = b
        else:
            out.append([a, b, sh])
    pieces = []
    for n, (a, b, sh) in enumerate(out):
        piece = dict(flash, f=[a, b], rect=list(flash["rect"]))
        piece["rect"][1] += sh
        piece["rect"][3] += sh
        for k, v in flash.items():                       # a per-frame value keeps its own frames
            if k not in ("f", "rect") and isinstance(v, list) and len(v) == fb - fa:
                piece[k] = v[a - fa:b - fa]
        if n and flash.get("id"):
            piece["id"] = f'{flash["id"]}.{n}'
        pieces.append(piece)
    return pieces


def take_pieces(cuts, dur, punch=(), fps=FPS, lead=LEAD_F, until=None, closes=()):
    """The take as framings, in film frames: [{f: [a, b], faces, who, cut, punch}]. Each of the show's camera shots
    is split where the person speaking changes, each part framed on the one who speaks it (wf1_speaker: a two-shot
    is cut between its two people as an editor cuts it), and at each `punch` frame (the payoff's cut-in to a
    close-up). The punch-in is always on the one speaking: when the payoff's word opens on a listener framing (the
    show's camera on the host while the guest talks) the close-up lands on the first speaker framing that opens inside
    the payoff (before `until`, the payoff's last frame), or there is none. A quiet stretch keeps the framing before
    it; a shot read before speaker spans existed is one piece on its faces."""
    segs = []
    for k, c in enumerate(cuts):
        spans = c.get("spans") or [dict(t0=c["t0"], t1=c["t1"], who="speaker", box=None)]
        for sp in spans:
            fa = 0 if (k == 0 and sp is spans[0]) else int(round(float(sp["t0"]) * fps)) + lead
            fb = int(round(float(sp["t1"]) * fps)) + lead
            if fb <= fa:
                continue
            box = sp.get("box")
            faces = [dict(box=box["box"], eyes=box["eyes"], samples=box.get("samples", []), score=1.0)] if box and sp.get("who") != "quiet" else None
            # person: the talker (wf1_speaker's identity, speaker spans only); shown: whose face the framing shows
            segs.append(dict(f=[fa, fb], faces=faces, who=sp.get("who") or "speaker", cut=k, punch=False,
                             person=sp.get("person") if sp.get("who", "speaker") == "speaker" else None, shown=sp.get("shown")))
    for i, sg in enumerate(segs):                     # a quiet stretch (or a reading with no face) keeps its neighbour's framing
        if sg["faces"] is None:
            same = [x for x in segs[:i][::-1] if x["cut"] == sg["cut"] and x["faces"]] or \
                   [x for x in segs[i + 1:] if x["cut"] == sg["cut"] and x["faces"]]
            sg["faces"] = same[0]["faces"] if same else list(cuts[sg["cut"]].get("faces") or [])
            sg["shown"] = same[0].get("shown") if same else sg.get("shown")
    out = []
    for sg in segs:
        if out and out[-1]["cut"] == sg["cut"] and out[-1]["faces"] == sg["faces"]:
            out[-1]["f"][1] = sg["f"][1]
            if out[-1]["who"] != "speaker":
                out[-1]["who"] = sg["who"]
                out[-1]["person"] = sg.get("person")
        else:
            out.append(dict(sg, f=list(sg["f"])))
    for p in sorted(int(x) for x in punch or ()):
        i = next((i for i, pc in enumerate(out) if pc["f"][0] <= p < pc["f"][1]), None)
        if i is None:
            continue
        a, b = out[i]["f"]
        end = out[-1]["f"][1] if until is None else int(until)
        speaking = out[i]["who"] == "speaker"
        if speaking and p - a < 9:                    # the payoff opens a framing already: that framing is the punch-in
            out[i]["punch"] = True
        elif speaking and b - p >= 9:
            out[i:i + 1] = [dict(out[i], f=[a, p]), dict(out[i], f=[p, b], punch=True)]
        else:                                         # the next cut, or a listener's framing: the speaker's first framing in the payoff
            k = next((k for k in range(i + 1, len(out)) if out[k]["who"] == "speaker" and p <= out[k]["f"][0] < end), None)
            if k is not None:
                out[k]["punch"] = True
    # A stretch the film check found bare (wf1_hold_fill.breaks): the framing changes there and back, a real cut, so
    # one framing never holds through it (17 Dec rating: 7.8 and 10.6 s of one face). The change goes the other way on
    # a framing that is already the close-up.
    for x, y in sorted((int(a), int(b)) for a, b in closes or ()):
        i = next((i for i, pc in enumerate(out) if pc["f"][0] <= x < pc["f"][1]), None)
        if i is None:
            continue
        a, b = out[i]["f"]
        y = min(y, b)
        if y - x < 9:
            continue
        mid = dict(out[i], f=[x, y], punch=not out[i]["punch"], hold_break=True)
        out[i:i + 1] = ([dict(out[i], f=[a, x])] if x > a else []) + [mid] + ([dict(out[i], f=[y, b])] if b > y else [])
    return out


def live_panel(piece, cover, faces, head, active_panel, inserts):
    """Whether the take's framing is shown as a fitted live panel on a page (a landscape single in close-up whose
    shoulders and gestures do not fit the portrait cover). Never on the payoff's punch-in: the payoff is his face, full
    bleed (17 Dec rating, film 14: the best line, "will pay you twice, at least 1.5x", shrank him to a strip on grey)."""
    if piece.get("punch") or piece.get("who") != "speaker" or active_panel or inserts or cover >= .65:
        return False
    return any(face[2] > .82 * cover for face in faces or []) or bool(head and head[1] - head[0] > cover)


def medium_face_h(faces, ph, up=TAKE_UP):
    """The medium framing's face share for a take whose faces (face_meta rows) sit in a picture ph pixels tall: the
    references' medium (TAKE_FACE_H), widened when the take's pixels would leave the punch-in less than PUNCH_STEP
    tighter (a small face in a 1080p two-shot reaches the 3x ceiling before a close-up)."""
    fh = max((float(f[3]) for f in faces or []), default=0.0)
    if fh <= 0:
        return TAKE_FACE_H
    return round(min(TAKE_FACE_H, up / PUNCH_STEP * fh * float(ph) / H), 4)


def stress_moves(holds, stress, edge=FPS, most=3 * FPS):
    """Moves for the holds the director left unbroken (speaker_moves' unresolved holds, frame bounds): each on the
    voice's strongest stress peak inside the hold, a second clear of its ends, and again in either part still longer
    than `most` (the director's own three seconds). The voice's emphasis places every one, by signal, never a clock;
    a stretch with no stress peak keeps its slow drift."""
    out, todo = [], [tuple(h) for h in holds or []]
    while todo:
        a, b = todo.pop()
        if b - a <= most:
            continue
        inner = [(s_, f) for f, s_ in stress or [] if a + edge <= f <= b - edge]
        if inner:
            f = int(max(inner)[1])
            out.append(f)
            todo += [(a, f), (f, b)]
    return sorted(out)


def build(script, sup, style_id, direction=None, *, read_report=None):
    """(l1, beats) for one short. script: {"title", "segments": [{"say", "pictures": [names]}]}; sup: the pack
    (wf1_short.supply); direction: {"display": [{"seg", "text"}], "past_segs": [i], "turn_seg": i, "arc": [...],
    "director": DIRECTOR_CONTRACT 4's beats, sections and asks}. With a director, each section takes its own layout,
    surface and pace, and the scene carries the Director's asks under ``devices`` for the palette to lay at the render."""
    st = STYLES[style_id]
    d = dict(aim_s=st["aim_s"], look=st["look"], family="podcast", share=st["share"], bed=True, title=False, tick_10s=1.5,
             band=dict(hold=(0.9, 2.6), never=3.0, ease_takes=True, motivated_frames=[], ease=0.85, shutter=0.5,
                       take_ease=TAKE_EASE, take_drift=TAKE_DRIFT))      # whips: the podcast band's own (into and out of picture runs)
    # tick_10s: a talking film (sound class T) carries the small tick layer on its display landings too (round1 thin-sound:
    # the references sound about 3 audible and 3-4 quiet events every 10 s; these films placed 1-4 sounds in 50 s)
    d.update(direction or {})
    coverage = sup.get("coverage")
    if not coverage:
        raise RuntimeError("podcast supply needs a word-addressed documentary coverage plan; refresh supply")
    import wf1_record
    record = coverage.get("record_example")
    thought = d.get("thought_experiment") or {}
    if thought:
        from wf1_experiment import local_windows
        coverage = dict(coverage, windows=local_windows(coverage, thought),
                        comparisons=[row for row in coverage.get("comparisons", [])
                                     if not (thought["first"] <= row["first"] and row["last"] <= thought["last"])])
        # Reuse the passing director’s speech units. A copy without phrase breaks
        # can take them from the reading of the same numbered words.
        d["caption_ends"] = d.get("caption_ends") or thought["caption_ends"]
    if d.get("archive_views"):
        coverage = dict(coverage, windows=[dict(w, archive_views=d["archive_views"].get(str(w["first"]), []))
                                           for w in coverage["windows"]])
    d["band"] = dict(d["band"], motivated_frames=[round(coverage["words"][m["word"]]["start"]*FPS)+LEAD_F
                       for m in coverage.get("moves", []) if m.get("why") and 0 <= m.get("word", -1) < len(coverage["words"])])
    clock = Clock(sup["words"], script)
    voices = {
        "cap": {"font": "InterDisplay-Bold.ttf", "px": 58, "track": 0, "shadow": {"a": 0.85, "blur": 0.006}},
        "dsp": dict(st["dsp"], shadow={"a": 0.85, "blur": 0.010}),
        "lab": {"font": "InterDisplay-Bold.ttf", "px": 38, "track": 6},
    }
    P = F.Plan(voices, sup.get("sounds") or {}, frame_ids=True)
    import config
    d["delivery_tail_s"] = float(config.OUTRO_DURATION_S)
    pal = dict(ink=st["ink"], accent=d.get("accent") or st["accent"], plate="#0A0A0A")
    drop = set(d.get("drop") or [])
    pics = {k: [r for r in v if r.get("title") not in drop and r.get('path') not in drop and os.path.basename(str(r.get("path"))) not in drop] for k, v in (sup.get("pictures") or {}).items()}
    pics = {k: v for k, v in pics.items() if v}
    footage = {int(ln["i"]): [c for c in ln.get("clips") or [] if os.path.basename(str(c.get("file") or c.get("path"))) not in drop
                              and c.get('path') not in drop and os.path.exists(str(c.get("path"))) and not c.get("dull")] for ln in sup.get("footage") or []}
    composed_stills=set(sup.get("composed_stills") or [])
    for candidates in footage.values():
        for candidate in candidates:
            if candidate["path"] in composed_stills:candidate["subject_motion"]=False
    # Clips fill the phone in every style: one too small to fill it within 3x is brought up first with a detail-keeping
    # scaler (fill_size), never put in a window card.
    footage = {i: [fill_size(c, sup.get("work"), sup.get("ffmpeg")) for c in lst] for i, lst in footage.items()}
    # The composed review's findings, each repaired where it was found (wf1_short._rebuild_rejected): a crop through a
    # face or a subject left outside the frame is framed again; a contradiction gives that one window's slot to its
    # next-ranked candidate and leaves the picture to every other window.
    # Findings are keyed on the candidate's own path (origin); a copy derived from it (text cleared) inherits the
    # candidate's reframe, so clip_meta frames it again.
    reframes = {(r.get("window"),r.get("origin") or r.get("path")) if isinstance(r, dict) else (None,r)
                for r in d.get("reframe") or []}
    # (window, path): that window's slot goes to its next candidate; (window, None): the window rests on the speaker.
    rejected_pairs = {(r.get("window"), r.get("origin") or r.get("path")) for r in d.get("reject") or []
                      if isinstance(r, dict) and (r.get("origin") or r.get("path") or (r.get("fault") == "speaker" and r.get("window") is not None))}
    take = sup["take"]
    keys, meta = {}, {}
    from placement_check import file_digest
    # A rescout can give identical bytes another filename. Carry its exact
    # window-local finding when both the original bytes and provenance match.
    findings = [*d.get("reject", []), *d.get("reframe", [])]
    known = {}
    for r in findings:
        if isinstance(r, dict) and r.get("origin_sha256") and r.get("source"):
            known.setdefault((r["origin_sha256"], r["source"]), []).append(r)
    if known:
        for candidates in [*footage.values(), *pics.values()]:
            for c in candidates:
                path = c["path"]
                if not os.path.isfile(path):
                    continue
                source = (c.get("source") or {}).get("url") or c.get("page")
                for r in known.get((file_digest(path), source), []):
                    pairs = reframes if r["fault"] == "reframe" else rejected_pairs
                    pairs.add((r["window"],path))
    def asset_id(kind, rec):
        path = rec["path"]
        import hashlib
        # Stable across a rescout that inserts or reorders unused candidates.
        identity = file_digest(path) if os.path.isfile(path) else hashlib.sha256(path.encode()).hexdigest()
        return kind + identity[:24]
    # the take's own shots (a show cut between cameras): each is framed on its own speaker. One file, one asset a shot
    tshots = [s_ for s_ in take.get("cuts") or [] if float(s_["t1"]) - float(s_["t0"]) > 0.2] or [dict(t0=0.0, t1=float(take["dur"]), faces=take.get("faces") or [])]
    for lst in pics.values():
        for rec in lst:
            if rec["path"] not in keys:
                keys[rec["path"]] = P.image(asset_id("p",rec), rec)
    for lst in footage.values():
        for c in lst:
            if c["path"] not in keys:
                keys[c["path"]] = P.video(asset_id("v",c), c)
    if True:                                     # every style's footage fills the phone: a portrait face under the seat is left out
        seat = float(st["cap_y"]) - 0.045

        def under_seat(c):
            return int(c.get("w") or W) <= int(c.get("h") or H) and any(f["box"][3] > seat and f["box"][3] - f["box"][1] > 0.3 for f in c.get("faces") or [])
        for i, lst in footage.items():
            ok = [c for c in lst if not under_seat(c)]
            if ok:
                footage[i] = ok
    # the voice ends on its last word; the programme holds a breath after it (the clip keeps the source's second
    # after the word), so the end card joins after the payoff, never over it
    f_voice_end = Clock.f(max(w["t1"] for w in clock.words)) if clock.words else Clock.f(clock.dur)
    f_end = max(min(f_voice_end + BREATH_F, int((float(take["dur"]) + LEAD_F / FPS) * FPS)), f_voice_end + 1)
    from renderer import outro_join_frames
    caption_handoff = max(f_voice_end, f_end - outro_join_frames(FPS, f_end / FPS))
    stress = F.voice_stress(sup)
    nseg = len(script["segments"])
    cap_y = float(st["cap_y"])
    seg_f = [Clock.f(clock.segs[i][0]) for i in range(nseg)]

    def seg_at(f):
        return max([i for i in range(nseg) if seg_f[i] <= f + 1] or [0])
    dr = d.get("director") or {}

    def word_frame(w):
        """The programme frame a spoken word (numbered in order) starts on; the first word's is the film's first frame."""
        if not (0 <= int(w) < len(clock.words)):
            return None
        return 0 if int(w) == 0 else max(Clock.f(clock.words[int(w)]["t0"]) - 1, 0)

    from wf1_publication import argument_of, compose_notes
    argument = argument_of(coverage.get("publication_argument"),len(clock.words))
    if argument:
        copy = d.get("publication_copy") or {}
        argument = dict(argument, **{k:copy[k].strip() for k in ("present","question")
                                     if isinstance(copy.get(k),str) and copy[k].strip()})
    argument_end = (word_frame(argument["last"]+1) or f_end) if argument else None
    # Bind source pictures to the very same spread word clock used by captions.
    reading = coverage.get('source_reading') or {}
    from wf1_source_frame import shared_presenter_region
    decode_region = shared_presenter_region(reading)
    entries = [(word_frame(r['first']), min(f_end, round(r['shot'][1]*FPS)+LEAD_F), r)
               for r in reading.get('voice_entries', [])]
    from wf1_source_frame import camera_follows_voice
    jcuts = [(a,b,row) for a,b,row in entries if 0 < b-a <= FPS
             and camera_follows_voice(row, tshots, coverage.get("speaking_turns") or [])]
    # Let the source camera run continuously through a short audio lead. Its
    # existing cut then reveals the incoming speaker, already in sync.
    entries = [entry for entry in entries if entry not in jcuts]
    views = sorted(reading.get('closing_views', []), key=lambda r:r['shot'][0])
    crops = []
    if views:
        from scene.continuity import closing_crops
        crops = closing_crops(take['path'], views, (take['w'],take['h']), FPS)
    closing = [(max(word_frame(r['first']), round(r['shot'][0]*FPS)+LEAD_F),
                min(f_end, round(r['shot'][1]*FPS)+LEAD_F), crop) for r,crop in zip(views,crops)]
    demo = reading.get("live_demo") or {}
    demo_span = (word_frame(demo["first"]), word_frame(demo["last"]+1) or f_end) if demo else None
    source_rows = []
    speakers = []
    from wf1_source_frame import reaction_portraits
    portraits = reading.get('speaker_inserts', []) + reaction_portraits(reading)
    sequence = reading.get('inserts', []) + portraits
    starts = {rec['first'] for rec in sequence}
    def source_span(rec, live):
        a = word_frame(rec['first'])
        b = min(f_end, Clock.f(clock.words[rec['last']]['t1']))
        if rec['last']+1 in starts:
            b = word_frame(rec['last']+1)
        elif rec['last'] == len(clock.words)-1 and live:
            b = f_end
        if live:
            lo,hi = rec['shot']
            a = max(a, round(lo*FPS)+LEAD_F if lo>0 else 0)
            b = min(b, round(hi*FPS)+LEAD_F)
        return a,b

    for rec in portraits:
        a,b = source_span(rec, True)
        if b > a:
            speakers.append((a,b,rec['tile']))
    for rec in reading.get('inserts', []):
        a,b = source_span(rec, 'panel_box' in rec)
        if (rec.get("episode_excerpt") or rec.get('demonstration')) and rec["last"] == len(clock.words)-1:
            b = f_end
        slot = f"source:{rec['first']}-{rec['last']}"
        if source_rows:
            a = max(a, source_rows[-1][1])
        if b <= a:
            continue
        if (slot,rec['path']) in rejected_pairs or (None,rec['path']) in rejected_pairs:
            if rec.get('tile'):
                lo,hi = rec.get('tile_shot',rec['shot'])
                first = max(a, round(lo*FPS)+LEAD_F if lo>0 else 0)
                last = min(b, round(hi*FPS)+LEAD_F)
                if first < last:
                    speakers.append((first,last,rec['tile']))
            continue
        if (slot,rec['path']) in reframes or (None,rec['path']) in reframes:
            left,top,right,bottom = rec['box']
            dx,dy = (right-left)*.07,(bottom-top)*.07
            wide = rec.get('panel_box')
            if not wide or wide == rec['box']:
                wide = [max(0.,left-dx),max(0.,top-dy),min(1.,right+dx),min(1.,bottom+dy)]
            rec = dict(rec,box=wide,reframe=True)
        name = rec['shows'] or 'Interview screen share'
        source = dict(url=script.get('source_url'),title=name,channel=script.get('source_credit'),
                      time_s=round(script.get('source_start',0)+rec['t'],3),box=rec['box'])
        if rec.get("episode_excerpt"):
            excerpt = coverage["story"]["callback"]
            source.update(time_s=rec["t"], excerpt=rec["episode_excerpt"], transcript=excerpt["transcript"],
                          action=coverage["callback"].get("action"))
        source_rows.append([a,b,'photo',name,dict(rec,provider='interview-frame',source_slot=slot,source=source,page=source['url'],
                            clause=' '.join(w['w'] for w in clock.words[rec['first']:rec['last']+1]),
                            clause_t=[coverage['words'][rec['first']]['start'],coverage['words'][rec['last']]['end']])])
    if demo:
        # On the personal outcome, keep the same redacted detail below the
        # synchronous presenter. The interview provides this claim's attribution.
        claims = [c for c in coverage.get("claims") or [] if c.get("speaker") == demo.get("speaker")
                  and c.get("subject") == c.get("speaker") and not c.get("stance")
                  and isinstance(c.get("start"), (float,int))]
        for row in list(source_rows):
            rec = row[4]
            if not (rec.get("demonstration") and rec.get("tile")):
                continue
            origin = script.get("source_start",0)
            cuts = [Clock.f(c["start"]-origin+LEAD_F/FPS) for c in claims]
            turn = next((f for f in sorted(cuts) if row[0] < f < row[1]), None)
            if turn is not None:
                source_rows.append([turn,row[1],*row[2:4],dict(rec, presenter_result=True)])
                row[1] = turn
    for page in d.get("demo_notes") or []:
        fig = page.get("figure")
        if not fig:
            continue
        a = word_frame(page["first"])
        b = min(Clock.f(clock.words[page["last"]]["t1"]), word_frame(page["last"]+1) or f_end,
                a+int(fig["seconds"]*FPS),f_end)
        same_view = any((r.get("origin") or r.get("path")) == fig["path"] and r.get("f") == [a,b]
                        for r in d.get("reject") or [])
        if b <= a or same_view:
            continue
        fact = page["facts"][0]
        source = fact["source"]
        rec = dict(fig,provider="publisher-demo",src=[0,(b-a)/FPS],name=page["demo_note"],
                   source=dict(url=source["url"],channel=source["publisher"],title=page["demo_note"],figure_url=fig["figure_url"]),
                   claim=fact["value"],clause=" ".join(w["w"] for w in clock.words[page["first"]:page["last"]+1]))
        source_rows.append([a,b,"clip",page["demo_note"],rec])
    source_rows.sort(key=lambda row:row[0])
    source_spans = [r[:2] for r in source_rows]
    def on_evidence(a,b):
        return a is not None and b is not None and any(a < end and start < b for start,end in source_spans)

    import wf1_display
    reading_spans = []
    timed_facts = []
    import wf1_publisher_reading
    reading_plan = wf1_publisher_reading.plan_of(d.get("publisher_reading"))
    coverage = wf1_publisher_reading.local_coverage(coverage, reading_plan)
    originals = d.get("display_facts") or []
    readings = reading_plan.get("readings") or []
    retired = set(reading_plan.get("camera_pages") or []) | {r["page"] for r in readings}
    pages = wf1_display.episode_pages([p for i,p in enumerate(originals) if i not in retired],
        dict(coverage, interview_cues=[dict(c,interview=script.get("source_url")) for c in coverage.get("interview_cues") or []
                                      if isinstance(c,dict)]), clock.words)
    pages = wf1_record.pages(pages, record, coverage["words"],
                             dict(url=script.get("source_url"), publisher=script.get("source_credit")),
                             script.get("source_start", 0), dr.get("beats") or [], d.get("caption_ends") or [])
    for r in readings:
        facts = originals[r["page"]]["facts"]
        if r.get("evidence"):
            facts = [dict(facts[0], value=r["body"],statement=r["body"],credit=r["credit"],
                          source=dict(r["source"],supports=[r["evidence"]]))]
        pages.append(dict(first=r["first"],last=r["last"],publisher_excerpt=r,facts=facts))
    tenure = reading_plan.get("comparison")
    tenure_span = None
    if tenure:
        cue = next((c for c in coverage.get("interview_cues",[]) if c["first"] <= tenure["first"] <= c["last"]
                    and c.get("speaker") == tenure["speaker"]), {})
        tenure_span = (word_frame(cue.get("first",tenure["first"])),word_frame(tenure["last"]+1) or f_end)
    record_span = (word_frame(record["first"]), word_frame(record["last"]+1) or f_end) if record else None
    thought_spans = []
    if thought:
        first, cite, turn = (word_frame(thought[k]) for k in ("first","citation","turn"))
        # A dated print can cease to be the subject before the first quantity is spoken.
        # Return to the live transition as soon as the named edition has been introduced.
        cited_ends = [word_frame(w["last"]+1) for w in coverage["windows"]
                      if w.get("name") == thought["title"] and thought["citation"] <= w["last"] < thought["turn"]]
        if cited_ends:
            turn = min(turn,max(cited_ends))
        pages = [p for p in pages if p["last"] < thought["first"] or p["first"] > thought["last"]
                 or any(f.get("source",{}).get("url") not in (thought["source"]["url"],script.get("source_url"))
                        for f in p["facts"])]
        thought_spans = [(first,cite,"definition"), (cite,turn,"citation")]
        for example in thought["examples"]:
            a = word_frame(example["first"])
            b = word_frame(example["last"] + 1) or f_end
            role = example["kind"]
            if example["first"] <= thought["setup"] < thought["accent"] <= example["last"]:
                setup, landing = word_frame(thought["setup"]),word_frame(thought["accent"])
                thought_spans.extend([(a,setup,"premise"),(setup,landing,"scale"),(landing,b,"landing")])
            elif role == "alternative":
                # Introduce the independent example, then release its credit on
                # the next sentence so the actual comparison can land in speech.
                seg = clock.words[example["first"]]["seg"]
                change = next((i for i in range(example["first"]+1,example["last"]+1)
                               if clock.words[i]["seg"] != seg), None)
                release = word_frame(change) if change is not None else b
                thought_spans.extend([(a,release,role),(release,b,"alternative_detail")])
            else:
                if role == "payoff" and clock.words[example["last"]]["seg"] == clock.words[-1]["seg"]:
                    b = f_end
                thought_spans.append((a,b,role))
    # A scenario on the same words as a sourced explanation shares its reading
    # surface. Give independent scenario steps their own remaining word interval.
    evidence = [p for p in pages if any(f.get("perspective") or f.get("excerpt") for f in p["facts"])]
    for page in list(pages):
        if not page.get("sequence") or page.get("sequence_kind") == "handoff":
            continue
        overlaps = [p for p in evidence if p["first"] <= page["last"] and page["first"] <= p["last"]]
        if not overlaps:
            continue
        pages.remove(page)
        edges = sorted({page["first"], page["last"]+1, *(max(page["first"],p["first"]) for p in overlaps),
                        *(min(page["last"],p["last"])+1 for p in overlaps)})
        for lo, hi in zip(edges, edges[1:]):
            steps = [step for step in page["sequence"] if lo <= step["at"] < hi]
            if len(steps) >= 2 and all(lo > p["last"] or hi <= p["first"] for p in overlaps):
                pages.append(dict(page, first=steps[0]["at"], last=hi-1, sequence=steps))
    # Hold the final dated record long enough to read into the same founder's
    # closing memory, then return to their face without repeating the byline.
    for history in list(pages):
        if history.get("sequence_kind") != "history":
            continue
        owner = history["facts"][0]
        steps = history["sequence"]
        if steps[-1]["source"] == owner["source"] or not any(s["source"] == owner["source"] for s in steps):
            continue
        tail = next((p for p in pages if p["first"] == history["last"] + 1
                     and p["last"] == len(clock.words) - 1 and len(p["facts"]) == 1
                     and (p["facts"][0].get("chain") or {}).get("stance") in wf1_display.OPINION_LABELS
                     and p["facts"][0].get("attribution") == owner.get("attribution")), None)
        if not tail or any(p is not tail and p["last"] >= tail["first"] for p in pages):
            continue
        release = clock.words[steps[-1]["at"]]["t0"] + 2.0
        end = next((i for i in range(history["last"], tail["last"]) if clock.words[i]["t1"] >= release), None)
        if end is not None:
            pages[pages.index(history)] = dict(history, last=end)
            pages.remove(tail)
    # The attributed scenario identifies its speaker throughout its visible interval.
    # Keep any part of the separate byline still needed on an adjacent clause.
    credits = [(p, p["facts"][0].get("attribution")) for p in pages if p.get("sequence")]
    credits.extend((p, f["perspective"]["speaker"]) for p in evidence for f in p["facts"] if f.get("perspective"))
    credits.extend((p, f["attribution"]) for p in pages for f in p["facts"]
                   if f.get("attribution") and (f.get("chain") or {}).get("stance") in wf1_display.ESTIMATE_LABELS)
    for page in list(pages):
        facts = page["facts"]
        if len(facts) != 1 or (facts[0].get("chain") or {}).get("stance") not in wf1_display.OPINION_LABELS:
            continue
        spans = [(page["first"], page["last"])]
        for panel, owner in credits:
            if facts[0].get("attribution") == owner:
                spans = [(a,b) for lo,hi in spans for a,b in
                         ((lo,min(hi,panel["first"]-1)),(max(lo,panel["last"]+1),hi)) if a<=b]
        if spans != [(page["first"], page["last"])]:
            pages.remove(page)
            pages.extend(dict(page,first=a,last=b) for a,b in spans
                         if clock.words[b]["t1"] - clock.words[a]["t0"] >= .45)
    # After the last documented event, the founder can deliver the resolution in their own voice.
    # Leave a closing state up when it brings additional evidence or explains a hypothetical.
    for n,page in enumerate(pages):
        if page.get("sequence_kind") != "history" or page["last"] != len(clock.words)-1:
            continue
        steps = page["sequence"]
        interview = page["facts"][0]["source"]
        if len(steps)>1 and steps[-1]["source"] == interview and any(s["source"] != interview for s in steps[:-1]):
            pages[n] = dict(page, last=steps[-1]["at"]-1, sequence=steps[:-1])
    pages.sort(key=lambda p: p["first"])
    story = coverage.get("story") or {}
    projects = wf1_display.research_phases(story, clock.words,
                  dict(url=script.get("source_url"), publisher=script.get("source_credit")))
    research_views = []
    instrument_scenes = []
    case_payoffs = []
    dial_asks = [ask for ask in dr.get("asks", []) if ask["dev"] == "analogy_dial"]
    for comparison in coverage.get("comparisons") or []:
        first, last = comparison["first"], comparison["last"]
        dial = next((ask for ask in dial_asks if first <= ask["at"]["w"] <= last), None)
        if dial:
            from wf1_principle import outside
            pages = [part for page in pages for part in outside(page, first, last)]
            instrument_scenes.append((word_frame(first), word_frame(last+1) or f_end, dial))
            continue
        episode = story.get("episode_start", 0) + coverage["words"][first]["end"]
        project = next((p for p in projects if p["last"] < first and
                        all(type(p["claim"].get(k)) in (int,float) for k in ("example_start","example_end"))
                        and p["claim"]["example_start"] <= episode <= p["claim"]["example_end"]), None)
        cases = wf1_display.research_comparison(comparison, project, clock.words) if project else None
        if cases:
            from wf1_principle import outside
            pages = [part for page in pages for part in outside(page, first, last)] + cases
            research_views.append((word_frame(project["last"]+1), word_frame(last+1) or f_end, comparison))
        elif not reading_plan:
            pages = wf1_display.comparison_pages(pages, comparison, clock.words)
            if comparison.get("application"):
                # Widen on the consequence to keep the original performance and
                # its return to the real situation on one continuous camera.
                case_payoffs.append((Clock.f(clock.words[comparison["reveal"]]["t0"]),
                                     word_frame(last+1) or f_end))
    import wf1_principle
    principle = d.get("principle_example")
    pages = wf1_principle.pages(pages, principle, clock.words)
    phases = sorted([*(d.get("model_phases") or []), *projects], key=lambda p: p["first"])
    model_spans = [(word_frame(wf1_display.model_claim_start(pages, p)), word_frame(p["last"]+1) or f_end)
                   for p in phases]
    pages = wf1_display.model_pages(pages, phases)
    if demo:
        # These words are one presentation. A retained broad explainer, or a
        # device on its opening, must not cover the camera or pre-empt the answer.
        notes = d.get("demo_notes") or []
        keep = [p for p in pages if p["last"] < demo["first"] or p["first"] > demo["last"]]
        if not notes:
            for page in pages:
                if page.get("gloss") and demo["first"] <= page["first"] < demo["cue"]:
                    term = demo.get("term_word")
                    first = term if type(term) is int and demo["first"] <= term < demo["cue"] else page["first"]
                    chain = page["facts"][0].get("chain") or {}
                    last = min(demo["cue"]-1, max(first,chain.get("last",page["last"])))
                    keep.append(dict(page,first=first,last=last,demo_note=chain.get("term") or "Definition"))
                    break
        pages = keep + notes
    if argument:
        # This reading supplies the speaker's interpretation and leaves their personal
        # reaction in the recorded voice. Preserve independent sources and excerpts.
        pages = [p for p in pages if not (argument["reaction"] <= p["first"] <= p["last"] <= argument["last"]
                 and all((f.get("chain") or {}).get("speaker") == argument["speaker"] and not f.get("excerpt")
                         for f in p["facts"]))]
    import wf1_reporting
    reporting = wf1_reporting.example(d.get("reporting_example"), len(clock.words), coverage.get("interview_cues", []))
    reporting_span = None
    if reporting:
        first, last = reporting["first"], reporting["last"]
        reporting_span = (word_frame(first), word_frame(last+1) or f_end)
        pages = [part for page in pages for part in wf1_principle.outside(page, first, last)]
    import wf1_approval
    approval = wf1_approval.example(d.get("approval_example"), len(clock.words))
    approval_span = None
    if approval:
        first, last = approval["first"], approval["last"]
        approval_span = (word_frame(first), word_frame(last+1) or f_end)
        pages = [part for page in pages for part in wf1_principle.outside(page, first, last)]
    import wf1_acted_contrast as acted
    contrast = acted.reading(d.get("acted_contrast", reading.get("acted_contrast")), len(clock.words))
    contrast_span = None
    contrast_entries = []
    if contrast:
        first, last = contrast["first"], contrast["last"]
        contrast_span = word_frame(first), word_frame(last+1) or f_end
        for lo,hi in acted.spans(contrast):
            pages = [part for page in pages for part in wf1_principle.outside(page,lo,hi)]
        # The incoming voice owns one cue while the source camera holds the smile.
        # The example returns with the speaker's own picture at the source cut.
        callback = word_frame(contrast["return_at"])
        for row in reading.get("voice_entries", []):
            lo, hi = row["shot"]
            if lo*FPS+LEAD_F <= callback < hi*FPS+LEAD_F and row.get("reaction"):
                contrast_entries.append((word_frame(row["first"]), round(hi*FPS)+LEAD_F, row))
        entries = [entry for entry in entries if entry not in contrast_entries]
        contrast_return = max([callback]+[hi for _,hi,_ in contrast_entries])
    # The take reader already located speakers in ordinary camera shots.
    # Screen-share presenter tiles are only one of the possible live returns.
    live_spans = [(round(sp["t0"]*FPS)+LEAD_F, round(sp["t1"]*FPS)+LEAD_F)
                  for shot in tshots for sp in shot.get("spans", []) if sp["who"] == "speaker"]
    personal_accounts = []
    research_pages = []
    for page in pages:
        a = word_frame(page["first"])
        b = min(f_end, Clock.f(clock.words[page["last"]]["t1"]))
        next_word = word_frame(page["last"] + 1)
        if next_word is not None:
            b = min(b, next_word)
        witness = page["facts"][0].get("chain") or {}
        if witness.get("witness") == "characterization":
            origin = script.get("source_start", 0)
            onset = clock.words[page["first"]]["t0"] + origin - LEAD_F/FPS
            claim = next((c for c in coverage.get("claims", []) if c.get("speaker") == witness["speaker"]
                          and isinstance(c.get("start"),(int,float)) and isinstance(c.get("end"),(int,float))
                          and c["start"] <= onset <= c["end"]), None)
            if claim:
                a = min(a,max([Clock.f(claim["start"]-origin)+LEAD_F]+[end for _,end,_ in timed_facts if end<=a]))
        if page.get("analogy_step"):
            a = Clock.f(clock.words[page["first"]]["t0"])
            b = Clock.f(clock.words[page["last"]+1]["t0"]) if next_word is not None else f_end
            if page.get("research_stage") and next_word is not None and not any(
                    q.get("research_stage") and q["first"] == page["last"]+1 for q in pages):
                b = next_word
        if page.get("case_phase") == "application" and page["last"] == len(clock.words)-1:
            b = caption_handoff
        if page.get("principle_plate") and page["last"] == len(clock.words)-1:
            b = f_end
        facts = page["facts"]
        if page.get("sequence") and facts[0].get("callback_source") and page["last"] == len(clock.words)-1:
            b = f_end
        # A speaker-led explanation already carries its report in voice and captions.
        # A quotation from an original or a qualified estimate has its own evidentiary work.
        qualified = page.get("estimate_landing") is not None or page.get("model_phase") or page.get("principle_plate") or page.get("sequence") or page.get("scope_cue") or any((f.get("chain") or {}).get("stance") in wf1_display.CONTEXT_LABELS or f.get("perspective") or (f.get("chain") or {}).get("stance") in wf1_display.OPINION_LABELS or
                        (f.get("chain") or {}).get("stance") in wf1_display.ESTIMATE_LABELS or
                        (f.get("chain") or {}).get("original") for f in facts)
        narrated = all(f.get("chain") and not f.get("relation") for f in facts)
        on_presenter = (any(lo <= a and b <= hi for lo,hi,_ in speakers)
                        or any(lo < b and a < hi for lo,hi in live_spans))
        # A summary of the speaker's own interview supplies provenance. Reserving
        # a reading surface for it displaced both the live camera and its timed words.
        if (narrated and not qualified and not page.get("demo_note") and
                all(wf1_display.personal_summary(f, script.get("source_url")) for f in facts)):
            personal_accounts.append(page)
            continue
        spoken_label = page.get("record_role") in ("inference", "memory") and F.norm_word(facts[0]["value"]) in F.norm_word(
            " ".join(w["w"] for w in clock.words[page["first"]:page["last"]+1]))
        if not wf1_display.audience_page(page) or spoken_label:
            # A research claim supplies the record only; the live picture and timed words keep the frame. So does a
            # record role whose label the speaker already says: its card would hold only research labels.
            research_pages.append(page)
            continue
        if page.get("viewer_line"):
            # The authored line is a short annotation over the live picture. Its interval is the annotation's own,
            # never the clause's: a clause-long reading layout left the speaker letterboxed over an empty dark frame
            # once the line had gone (26 Nov).
            if b > a:
                timed_facts.append((a, min(b, a + VIEWER_LINE_F), page))
            continue
        own_account = d.get("caption_ends") and all(
            f.get("chain") and f["chain"].get("speaker") == f["chain"].get("subject") for f in facts)
        if b > a and (page.get("demo_note") or qualified or not (on_evidence(a,b) or ((on_presenter or own_account) and narrated))):
            timed_facts.append((a,b,page))
    # Retained directions can predate the claims chain. A dense attributed block
    # still gets a reading interval, with all its authored copy and provenance.
    def opinion_byline(facts):
        if len(facts) != 1:
            return False
        stance = (facts[0].get("chain") or {}).get("stance")
        return stance in wf1_display.OPINION_LABELS or (
            stance == "personal_estimate" and facts[0]["source"].get("url") == script.get("source_url")
            and not facts[0].get("excerpt"))

    def needs_reading_page(facts):
        if opinion_byline(facts):
            return facts[0]["chain"].get("stance") == "observation" or bool(facts[0]["chain"].get("witness"))
        if any(f.get("excerpt") or f.get("chain") or wf1_display.source_statement(f, script.get("source_url")) for f in facts):
            return True
        if not any(f.get("attribution") for f in facts):
            return False
        rows = wf1_display.typeset(facts, P.R, DISPLAY_W * W, str.upper if st["upper"] else str)
        return len(rows) > 4

    report_spans = [(a, b) for a, b, page in timed_facts if not page.get("viewer_line") and (page.get("analogy_step") or page.get("model_phase") or page.get("principle_plate") or page.get("record_role") or page.get("scope_cue") or page.get("sequence") or page.get("episode_example") or needs_reading_page(page["facts"]))]

    # A remembered figure or reversal can live in the spoken cue and the show's own
    # shot. Release the timeline on the authored word, preserving the entire source frame.
    live_beats = {}
    for a,b,page in timed_facts:
        steps = page.get("sequence") or []
        for i,step in enumerate(steps):
            if step.get("beat") in ("figure", "turn"):
                start = word_frame(step["at"])
                end = word_frame(steps[i+1]["at"]) if i+1 < len(steps) else b
                if a <= start < end <= b:
                    live_beats[start] = (end,step["beat"],step["at"])
    publisher_spans = {(a,b) for a,b,p in timed_facts if p.get("publisher_excerpt")}
    credited_spans = {(a,b) for a,b,p in timed_facts if (p.get("publisher_excerpt") or {}).get("credit")}
    phase_spans = [(a,b) for a,b,p in timed_facts if p.get("model_phase") and not p.get("viewer_line")]
    source_pages = phase_spans + [(a,b) for a,b,p in timed_facts if not p.get("viewer_line")
                                  and any(f.get("excerpt") or f.get("perspective") for f in p["facts"])]
    for span in (reporting_span, approval_span):
        if span:
            source_pages.append(span)
            report_spans.append(span)
    if source_pages:
        coverage = dict(coverage, windows=[
            dict(w, on_take=True) if not w.get("publisher_camera") and any(lo <= round(w["t0"]*FPS)+LEAD_F+1 and
                round(w["t1"]*FPS)+LEAD_F <= hi+1 for lo,hi in source_pages) else w
            for w in coverage["windows"]])
    # A retained Director can predate the source reading. The original takes its word's
    # visual slot, while continuous rhythm direction still spans the film.
    comparison_spans = [(word_frame(c["first"]), Clock.f(clock.words[c["last"]]["t1"]))
                        for c in (coverage.get("comparisons") or []) + (coverage.get("speaker_claims") or [])]
    comparison_spans.extend((word_frame(e["first"]), Clock.f(clock.words[e["last"]]["t1"]))
                            for e in coverage.get("episode_examples") or [])
    if thought:
        comparison_spans.append((word_frame(thought["first"]),word_frame(thought["last"]+1) or f_end))
    comparison_spans.extend((a,b) for a,b,p in timed_facts if p.get("scope_cue"))
    # A first-person conclusion after the route has its own treatment: the original
    # voice, camera and exact captions. Distinct sourced claims retain their pages.
    return_voices = {word_frame(c["first"]):c["speaker"] for c in d.get("claims") or []
               if c.get("speaker") == c.get("subject") and not c.get("stance")
               and c.get("last") == len(clock.words)-1 and any(
                   r["speaker"] == c["speaker"] and r["last"] < c["first"] for r in coverage.get("handoffs") or [])
               and not any(w["last"] >= c["first"] for w in coverage["windows"] if not w.get("on_take"))}
    returns = [(frame,f_end) for frame in return_voices]
    if record_span:
        comparison_spans.append(record_span)
    if principle:
        if principle.get("film_sources") or principle.get("film_source"):
            comparison_spans.extend((word_frame(p["first"]),word_frame(p["last"]+1) or f_end)
                                    for p in d.get("display_facts") or []
                                    if p["first"] < principle["setup"] and any(
                                        (f.get("chain") or {}).get("stance") == "framework" for f in p["facts"]))
        comparison_spans.append((word_frame(principle["setup"]),word_frame(principle["last"]+1) or f_end))
    comparison_spans.extend(model_spans)
    for window in coverage["windows"]:
        review = (window.get("example") or {}).get("review")
        if review:
            comparison_spans.append((word_frame(review["intro_first"]),word_frame(review["last"]+1) or f_end))
    comparison_spans.extend(returns)
    if demo_span:
        comparison_spans.append(demo_span)
    if tenure_span:
        comparison_spans.append(tenure_span)
    comparison_spans.extend(source_pages)
    if contrast:
        # These are live pictures with type outside them. The original camera
        # and its palette moves still own the reaction and the spoken snap.
        live_example = [(contrast_span[0],word_frame(contrast.get("example_at",contrast["gesture"]))),
                        (word_frame(contrast["gesture"]),word_frame(contrast["after"])),
                        (contrast_return,contrast_span[1])]
        source_pages.extend(live_example)
        report_spans.extend(live_example)
    comparison_spans.extend((a,b) for a,b,page in timed_facts if page.get("sequence"))
    if (source_rows or comparison_spans) and dr:
        def separate_ask(ask):
            a = word_frame(ask['at']['w'])
            b = (word_frame((ask.get('until') or ask['at'])['w']) or a or 0) + 1
            if a is None:
                return False
            if any(ask is dial for _, _, dial in instrument_scenes):
                return True
            return (not any(a < hi and lo < b for lo,hi in comparison_spans)
                    and (ask['dev'] == 'contour' or not on_evidence(a,b)))
        dr = dict(dr,asks=[ask for ask in dr.get('asks',[]) if separate_ask(ask)])

    def seg_span(i):
        return (seg_f[i], min(Clock.f(clock.segs[i][1]) + 6, f_end)) if 0 <= i < nseg else (None, None)
    secs = []                                            # the Director's sections as frame ranges: (f0, f1, section)
    if dr:
        for s_ in dr.get("sections") or []:
            a_, b_ = _director().section_frames(s_, word_frame, seg_span, f_end)
            if a_ is not None and b_ is not None and b_ > a_:
                secs.append((int(a_), int(b_), s_))
        if secs:
            secs[-1] = (secs[-1][0], max(secs[-1][1], f_end), secs[-1][2])

    def section_at(f):
        return next((s_ for a_, b_, s_ in secs if a_ <= f < b_), None)

    def layout_at(f):
        """The layout of the Director's section at frame f (the style's own when there is no director)."""
        s_ = section_at(f)
        return LAYOUT_AS.get((s_ or {}).get("layout"), st["layout"]) if s_ else st["layout"]
    # ---- the payoff is his face: the film's turn lands on the first word of the sentence the caller named (else the last)
    ts = d.get("turn_seg")
    ts = int(ts) if isinstance(ts, int) and 0 < ts < nseg else (nseg - 1 if nseg > 1 else None)
    turn_f = max(seg_f[ts] - 1, 0) if ts is not None else None
    if turn_f is not None and f_voice_end - turn_f > 9 * FPS and nseg > 1:      # a payoff longer than nine seconds would leave the close bare
        ts = nseg - 1
        turn_f = max(seg_f[ts] - 1, 0)
    # the story's own turn, before the payoff (the direction names it apart): the sound's turn hit and the music's drop
    sts = d.get("story_turn_seg")
    story_turn_f = max(seg_f[sts] - 1, 0) if isinstance(sts, int) and 0 < sts < nseg and (turn_f is None or seg_f[sts] - 1 < turn_f - FPS) else None
    # the payoff is his face, but never more than its last four seconds: a long close on one framing is a held picture
    # (the gap fill's last frame, fill_holes)
    f_last = max(turn_f - 6, f_voice_end - int(4.0 * FPS)) if turn_f is not None else f_voice_end - 45
    # the take as framings: each stretch on the one who speaks it, the payoff a punch-in. One file, one asset a framing
    punches = [turn_f] if turn_f is not None and turn_f > 2*FPS else []
    if story_turn_f and all(not (w["t0"] - 2 <= story_turn_f/FPS <= w["t1"] + 2)
                            for w in coverage["windows"]) and all(abs(f-story_turn_f)>3*FPS for f in punches):
        punches.append(story_turn_f)
    hold_fill = d.get("hold_fill") or {}
    pieces = take_pieces(tshots, float(take["dur"]), punch=punches,
                         until=f_voice_end, closes=hold_fill.get("breaks") or ())
    # the opening and the payoff on the person who says them, by face (wf1_identity): the show's camera on a listener
    # there is reframed on the talker in a wide shot, or the cut to his own framing is retimed onto the line
    import wf1_identity
    identity = d.get("speaker_identity") or {}
    talker_lines = [dict(what="opening", f=[0, LEAD_F + int(wf1_identity.SLIP_MAX_S * FPS)],
                         person=wf1_identity.talker_at(identity, script, LEAD_F, FPS, LEAD_F))]
    if punches:
        talker_lines.append(dict(what="payoff", f=[turn_f, f_voice_end],
                                 person=wf1_identity.talker_at(identity, script, turn_f + 1, FPS, LEAD_F)))
    pieces, talker_rows = wf1_identity.on_the_talker(pieces, tshots, talker_lines, fps=FPS, lead=LEAD_F)
    for k, pc in enumerate(pieces):
        key = P.video("main" if k == 0 else f"own:cut{k}", dict(path=take["path"], w=take["w"], h=take["h"], fps=take.get("fps") or FPS, seconds=take["dur"]))
        fm = F.face_meta(dict(faces=pc["faces"] or take.get("faces") or []))
        if fm:                                           # a speaker's head, not a face-shaped thing on the shelf behind him
            tall = max(f[3] for f in fm)
            fm = [f for f in fm if f[3] >= 0.5 * tall]
        up = float(d.get("take_up", TAKE_UP))
        meta[key] = dict(pw=int(take["w"]), ph=int(take["h"]), faces=fm, max_up=up,
                         face_h=(TIGHT_FACE_H if pc.get("hold_break") and hold_fill.get("tight") else PUNCH_FACE_H)
                         if pc["punch"] else medium_face_h(fm, int(take["h"]), up))
        pc["key"] = key
        if fm:
            meta[key]["track"] = next((f["samples"] for f in pc["faces"] if f.get("samples")), [])
    from placement_check import CONTRACT as placement_contract, check
    from wf1_coverage import checked_proposals, require_coverage, originals_of
    checker=lambda rows:check(rows,script,clock,sup['work'],sup['ffmpeg'])
    # A replay can carry the delivered edit's time ranges and source-backed
    # picture decisions. Compose those cuts again through the current engine.
    # A new film makes its picture decisions below as usual.
    archive = sup.get("archived_placement_plan")
    if archive is not None:
        if archive["report"].get("contract") == placement_contract:
            ins, placement_report = archive["rows"], dict(archive["report"], spend=[])
        else:
            ins, placement_report = checker(archive["rows"])
        placement_report["replayed_from"] = archive["run_id"]
    else:
        ins,placement_report=checked_proposals(coverage,footage,pics,f_end/FPS,checker,composed_stills,
            rejected=rejected_pairs,originals=originals_of(sup['work']),cut_dir=os.path.join(sup['work'],'fresh-intervals'),ffmpeg=sup['ffmpeg'])
        ins, fill = fill_holes(ins, coverage, footage, pics, script, seg_f, LEAD_F+FPS, f_last, stress, checker,
                               placement_report.get("rejected_paths") or [], composed_stills,
                               originals=originals_of(sup["work"]), cut_dir=os.path.join(sup["work"], "fresh-intervals"),
                               ffmpeg=sup["ffmpeg"])
        placement_report["gap_fill"] = {k: v for k, v in fill.items() if k != "spend"}
        placement_report["spend"].extend(fill["spend"])
        # the film's unused pictures, each checked on the words under it, fill bare take outside every window before any
        # designed card (wf1_hold_fill) does
        ins, stretch = fill_stretches(ins, coverage, footage, pics, script, seg_f, LEAD_F+FPS, f_last, stress, checker,
                                      placement_report.get("rejected_paths") or [], composed_stills)
        placement_report["stretch_fill"] = {k: v for k, v in stretch.items() if k != "spend"}
        placement_report["spend"].extend(stretch["spend"])
    from wf1_coverage import action_holds
    from placement_check import legacy_detail
    def detail(row, action):
        geometry = legacy_detail(row, sup["work"], sup["ffmpeg"], action)
        cost = geometry.pop("framing_spend", None)
        if cost:
            placement_report["spend"].append(cost)
        return geometry
    if demo_span:
        # A previously checked tutorial may still be present in a retained score.
        # Re-seat just the words now covered by the demonstrator and their own UI.
        ins, _ = _director().hold_take(ins,[demo_span],min_f=1,fps=FPS)
    from wf1_scoped_reading import represented_excerpt
    ins = [row for row in ins if not represented_excerpt(row,readings,originals,coverage)]
    ins = action_holds(ins, coverage, FPS, LEAD_F, detail)
    for row in ins:
        if row[2] == "clip" and row[4].get("reframe") and "action_end" not in row[4]:
            row[4].update(detail(row, False))
    if source_rows:
        ins, _ = _director().hold_take(ins,source_spans,min_f=1,fps=FPS)
        ins = sorted(ins+source_rows,key=lambda row:row[0])
    for row in ins:
        rec = row[4]
        origin = (rec.get("text_cleared") or {}).get("from_path") or rec["path"]
        if rec.get("approved_crop") and rec.get("approved_media") != file_digest(rec["path"]):
            rec.pop("approved_crop")
        if (rec.get("window"),origin) in reframes or (None,origin) in reframes:
            # A finding on another slice of the same file must not widen a
            # previously approved composition on its own words.
            exact = any(r.get("f") == row[:2] and r.get("source_slice") == rec.get("src")
                        and r.get("window") == rec.get("window") and r.get("path") == origin
                        for r in d.get("reframe", []) if isinstance(r, dict))
            if not rec.get("approved_crop") or exact:
                row[4] = dict(rec,reframe=True)
                if rec.get("provider") == "primary-document":
                    from wf1_documents import uncropped_image
                    row[4] = uncropped_image(row[4])
    if principle:
        from wf1_documents import uncropped_image
        kept = []
        film_seen = False
        film_sources = set(principle.get("film_sources") or [])
        if principle.get("film_source"):
            film_sources.add(principle["film_source"])
        for row in ins:
            rec = row[4]
            if rec.get("page") and rec["page"] == principle.get("cover_source"):
                row = [*row[:4], dict(uncropped_image(rec),reframe=True)]
            elif row[2] == "clip" and (
                    (rec.get("source") or {}).get("url") or rec.get("page")) in film_sources:
                if film_seen:
                    continue
                film_seen = True
                row = [row[0], min(row[1],row[0]+2*FPS), *row[2:]]
                row[4] = dict(rec,film_example=principle.get("film_label") or row[3])
            kept.append(row)
        ins = kept
    for row in ins:                                      # a clip the check cut clear of another editor's text is a new file
        if row[4]["path"] not in keys:
            keys[row[4]["path"]] = (P.video if row[2] == "clip" else P.image)(asset_id("v" if row[2]=="clip" else "p",row[4]), row[4])
        if row[4].get("foley") and keys.get(row[4]["path"]) in P.assets:
            # the object the check saw in this picture (placement_check foley): its landing sounds as that object
            # (worker/score/sound_screen.py)
            P.assets[keys[row[4]["path"]]]["foley"] = str(row[4]["foley"])
    coverage_report = require_coverage(ins, coverage, f_end/FPS, final=archive is not None or bool(d.get('coverage_final')))
    past = {int(i) for i in d.get("past_segs") or [] if isinstance(i, int)}
    cut_pts, drive_ids, mono_spans, bright = [], set(), [], []
    # Match inserts locally in bleed(); the interview anchors the programme-wide grade.
    look_pics = [take["still"]] if take.get("still") else []
    tcuts = [pc["f"][0] for pc in pieces[1:]]          # the take's own cuts and its cuts between speakers, in film frames
    from wf1_coverage import speaker_moves, move_frame
    composed_spans = [r[:2] for r in ins] + [[lo,hi] for lo,hi,_ in speakers] + [list(span) for span in source_pages]
    composed_spans.extend([a,b] for a,b in returns)
    composed_spans.extend([a,b] for a,b,p in timed_facts if p.get("scope_cue") or p.get("sequence_kind") == "handoff")
    # A short establishing cut plus a source reading already accounts for the whole cue.
    # Reuse the Director's camera moves where every other window has a live return.
    established = set()
    if any(r.get("original") for r in readings):
        for a,b,_,_,rec in ins:
            i = rec.get("window")
            if type(i) is int and 0 <= i < len(coverage["windows"]):
                w = coverage["windows"][i]
                if a <= round(w["t0"]*FPS)+LEAD_F and b >= round(w["t1"]*FPS)+LEAD_F:
                    established.add(i)
    covered_reading = reading_plan and all(i in established or w.get("publisher_camera") or w.get("on_take")
                                           for i,w in enumerate(coverage["windows"]))
    if (reporting_span == (0,f_end)) or (demo and demo["first"] == 0 and demo["last"] == len(clock.words)-1 and not coverage["windows"]) or covered_reading or (record and not coverage["windows"]) or (thought and all(w.get("on_take") for w in coverage["windows"])) or (coverage.get("episode_examples") and not coverage["windows"]) or (coverage.get("callback") and not coverage.get("windows") and not rejected_pairs
            and any(r[4].get("episode_excerpt") for r in ins)):
        # Both the local demo and the remaining camera passages landed on their directed words.
        resolved_moves,move_spend = coverage.get("moves", []), []
    else:
        resolved_moves,move_spend=speaker_moves(coverage,composed_spans,f_end,tcuts,sup['work'])
    signal_moves = stress_moves(coverage.get('unresolved_holds'), stress)
    d['band']['motivated_frames']=sorted({move_frame(coverage,m,FPS,LEAD_F) for m in resolved_moves} | set(signal_moves))
    placement_report['spend']+=move_spend
    if jcuts:
        coverage_report["j_cuts"] = [dict(f=[a,b], picture=row["listener"], voice=row["speaker"])
                                     for a,b,row in jcuts]
    coverage_report['speaker_moves']=resolved_moves
    coverage_report['stress_moves']=signal_moves
    coverage_report['take_pieces']=[dict(f=pc["f"], who=pc["who"], punch=pc["punch"], cut=pc["cut"], person=pc.get("person"),
                                         **{k: pc[k] for k in ("slip", "repaired") if pc.get(k)}) for pc in pieces]
    coverage_report['speaker_on_camera']=take.get("on_camera")
    # The Director's devices that stand on the speaker (a lamp relights his take, the world goes negative round him, a
    # spotlight finds his face) need him on screen over their span: the take holds there and the cutaways step round it
    # (coverage and the speaker's moves were measured above, before the hold, so their cached checks stay valid)
    pre = []
    if dr:
        DR = _director()
        pre, _ = DR.palette_asks(dr, word_frame, seg_span, None, f_end)
    # Preserve the director's depth shot before opening the wider tracked portrait.
    depth_spans = [ask["f"] for ask in pre if ask.get("dev") == "behind" and isinstance(ask.get("f"), list)]
    if pre and take.get("on_camera") is not False:
        held = DR.take_spans(pre, f_end)
        if held:
            other = [row for row in ins if row[4].get('provider') not in ('interview-frame','publisher-demo')]
            other, cleared = DR.hold_take(other, held, fps=FPS)
            ins = sorted(other+source_rows,key=lambda row:row[0])
            coverage_report['take_held'] = dict(spans=held, cleared_f=cleared)

    # Full-page authored type takes the screen. A documentary insert underneath would
    # report source footage and motion that cannot be seen, or date a later archival event.
    pages=[ask["f"] for ask in pre if ask.get("dev")=="type_run" and ask.get("words")
           and isinstance(ask.get("f"),list) and len(ask["f"])==2]
    if pages:
        other,cleared=DR.hold_take([row for row in ins if row[4].get('provider') not in ('interview-frame','publisher-demo')],pages,min_f=1,fps=FPS)
        ins=sorted(other+source_rows,key=lambda row:row[0])
        coverage_report["authored_pages"]=dict(spans=pages,cleared_f=cleared)
    # A short program citation can share the live closing interview. Longer verbatim
    # excerpts retain their dedicated reading surface.
    live_citations = {(a,b) for a,b,p in timed_facts if p["last"] == len(clock.words)-1
                      and all(f.get("perspective") and (f.get("program_entry") or not f.get("excerpt")) for f in p["facts"])}
    live_citations.update((a,b) for a,b,p in timed_facts if len(p["facts"]) == 1
                          and p["facts"][0].get("perspective", {}).get("stance") == "concern"
                          and p["facts"][0].get("excerpt"))
    gestures = [(a,b,p["analogy_step"]) for a,b,p in timed_facts if (p.get("analogy_step") or {}).get("gesture")]
    # In one camera shot, establish the demonstrator’s framing during the lead-in
    # so a hand already in motion is visible before its next verbal label.
    for a,b,page in timed_facts:
        if page.get("analogy_step") and not page["analogy_step"].get("gesture"):
            next_gesture = next((step for lo,hi,step in gestures if lo == b), None)
            if next_gesture:
                shot = next((s for s in tshots if s["t0"] <= (b-LEAD_F)/FPS < s["t1"]), None)
                if shot:
                    gestures.append((max(a,round(shot["t0"]*FPS)+LEAD_F),b,next_gesture))
    # Fit all visible gesture extents from this source shot once, including its setup.
    # A definition or independent reading can still use its approved seat on the same words.
    study_seats = []
    for lo, hi, comparison in research_views:
        for shot in tshots:
            start = round(shot["t0"] * FPS) + LEAD_F
            end = round(shot["t1"] * FPS) + LEAD_F
            regions = [step["box"] for step in comparison.get("steps", []) if step.get("gesture")
                       and step.get("box") and start <= word_frame(step["at"])+1 < end]
            if regions:
                from scene.motion import gesture_region
                crop = gesture_region(regions, [face["box"] for face in shot.get("faces", [])])
                study_seats.append((max(lo,start), min(hi,end), crop))
    dated_spans = {(a,b) for a,b,p in timed_facts if any(f.get("record") for f in p["facts"])}
    live_citations.update(phase_spans)
    live_citations.update(publisher_spans)
    live_citations.update(dated_spans)
    comparison_landings = {word_frame(p["sequence"][-1]["at"]): b for a,b,p in timed_facts
                           if p.get("sequence_kind") == "comparison"}
    hypotheticals = [w["interview_hypothetical"] for w in coverage["windows"] if w.get("interview_hypothetical")]
    closing_estimates = {word_frame(p["estimate_landing"]): f_end for _,_,p in timed_facts
                         if p.get("estimate_landing") is not None}
    comparison_landings.update({a:b for a,b,p in timed_facts if p.get("analogy_step")})
    if source_pages:
        pinned = [row for row in ins if row[4].get("approved_crop") and
                  any(lo < row[1] and row[0] < hi for lo,hi in publisher_spans)]
        ins, _ = _director().hold_take([row for row in ins if row not in pinned], source_pages, min_f=1, fps=FPS)
        ins = sorted(ins+pinned, key=lambda row:row[0])
    import wf1_evidence_reading
    references = (sup.get("referent_research") or coverage.get("research_context") or {}).get("references", [])
    ins = wf1_evidence_reading.seat(ins, coverage, references, word_frame, len(clock.words), f_end)
    readings = [(a,b,r) for a,b,_,_,r in ins if r.get("spoken_reading")]
    for lo,hi,rec in readings:
        window = coverage["windows"][rec["window"]]
        remaining = []
        for a,b,page in timed_facts:
            facts = page["facts"]
            if (len(facts) == 1 and facts[0].get("example") and facts[0]["source"].get("url") == rec.get("page")
                    and window["first"] <= page["first"] <= page["last"] <= window["last"]):
                continue
            if opinion_byline(facts) and a < hi and lo < b:
                remaining.extend((x,y,page) for x,y in ((a,min(b,lo)),(max(a,hi),b)) if x < y)
            else:
                remaining.append((a,b,page))
        timed_facts = remaining
    # Bind the compact editorial reading to the selected source slices, after device holds.
    # On a rebuilt edit only a change in those pixels, words or claims needs another reading.
    import wf1_field_report
    account = wf1_field_report.account(d)
    report = {}
    report_cards = []
    if account and read_report:
        report, cost = read_report(account, clock.words, ins)
        placement_report["spend"].extend(cost)
    if report:
        recall = account["recall"]
        scope = account["estimate"]
        turn, outcome = word_frame(report["workflow_at"]), word_frame(report["outcome_at"])
        end = min(f_end, Clock.f(clock.words[recall["last"]]["t1"]))
        credit = scope["speaker"] + "’s conversations with " + scope["subject"]
        question_start = word_frame(account["question"]["first"])
        report_cards.extend([(question_start,turn,"",credit,""),
                             (turn,outcome,report["workflow"],"Core workflow · Illustration",""),
                             (outcome,end,"",credit,"")])
        evidence_spans = []
        retained = []
        report["illustrated"] = []
        for i,(a,b,kind,name,rec) in enumerate(ins):
            illustration = report["pictures"].get(i)
            if not illustration:
                retained.append([a,b,kind,name,rec])
                continue
            evidence_spans.append((a,b))
            if illustration["kind"] == "illustration":
                report["illustrated"].append(dict(window=rec.get("window"), f=[a,b], title=illustration["title"]))
                report_cards.append((a,b,illustration["body"],"Illustration · "+illustration["title"],""))
            else:
                retained.append([a,b,kind,name,dict(rec, field_example=illustration)])
        ins = retained
        def carries_other_evidence(a,b,page):
            facts = page["facts"]
            if len(facts) != 1:
                return True
            fact = facts[0]
            if (fact.get("chain") or {}).get("stance") == "recollection" and fact.get("attribution") == recall["speaker"] and page["first"] == recall["first"]:
                return False
            if fact.get("source",{}).get("url") != script.get("source_url") or fact.get("chain"):
                return True
            # A verbatim slice can be read in its original timed caption over the example.
            value = [F.norm_word(w) for w in str(fact.get("value","")).split()]
            spoken = [F.norm_word(w["w"]) for w in clock.words[page["first"]:page["last"]+1]]
            repeats = value and any(spoken[i:i+len(value)] == value for i in range(len(spoken)))
            return not (repeats and any(lo < b and a < hi for lo,hi in evidence_spans))
        timed_facts = [(a,b,page) for a,b,page in timed_facts if carries_other_evidence(a,b,page)]
        report_spans.extend((a,b) for a,b,*_ in report_cards)
    # Reserve picture space for actual multi-line performances on the speaker.
    # Read the same hold and word clock as the palette, including its implicit exit.
    said = [[w["w"], Clock.f(w["t0"])-1, Clock.f(w["t1"]), int(w["seg"])] for w in clock.words]
    stacks = []
    for ask in pre:
        if ask.get("dev") != "staircase" or len(ask.get("lines") or []) < 2:
            continue
        from scene.palette import kit
        lines = [line if isinstance(line, dict) else {"t":line} for line in ask["lines"]]
        first, end, _ = kit.span(dict(dur_f=f_end, said=said), ask, need=int(ask.get("hold",36)),
                                 text=" ".join(str(line.get("t","")) for line in lines))
        entry = min(line["at"] for line in lines) if all(isinstance(line.get("at"), int) for line in lines) else first
        stacks.append((max(0, max(first,entry)-8), min(f_end,end+8), ask["id"]))

    def quote_panel(fa, fb, clock_start):
        # The original camera can cut to a listener halfway through one speaker's account.
        # The preceding complete sentence takes its own cited reading interval.
        complete = [i for i,(_,end) in enumerate(clock.segs) if end <= clock_start+.12]
        if not script.get("source_credit"):
            return False
        segment = complete[-1] if complete else 0
        if segment not in (reading.get('quote_segments') or []):
            return False
        claim = next((c for c in d.get("claims") or [] if clock.words[c["first"]]["seg"] <= segment
                      <= clock.words[c["last"]]["seg"]), None)
        line = claim["report"] if claim else str(script["segments"][segment]["say"]).strip()
        if not complete:
            # Open a listener shot on the attributed words being heard, until
            # the interview cuts to the actual speaker. Use the whole off-camera
            # phrase even when a finish divides that source shot into two pieces.
            off = next((r for r in coverage.get("off_camera", []) if r["first"] == 0), None)
            if not off:
                return False
            claim = None
            phrase = [w["w"] for w in clock.words[:off["last"]+1]]
            punctuated = [i+1 for i,w in enumerate(phrase) if w.endswith((",", ".", "?", "!", ";"))]
            line = " ".join(phrase[:punctuated[-1]] if punctuated else phrase).rstrip(",;")
        if not line:
            return False
        P.page([fa,fb],"#171B23","#0D1015",grain=.018)
        source_time = script.get("source_start", 0) + clock.segs[segment][0] - LEAD_F/FPS
        stamp = int(source_time)
        citation = f'{script["source_credit"]}  ·  {stamp//60}:{stamp%60:02d}'
        if claim:
            label = wf1_display.ESTIMATE_LABELS.get(claim.get("stance"))
            byline = f'{claim["speaker"]} · {label}' if label else f'{claim["speaker"]} reports'
        else:
            byline = next((s.get("speaker") for s in script.get("speaking_turns", [])
                           if all(type(s.get(k)) in (int,float) for k in ("start","end"))
                           and s["start"] < script.get("source_start",0)+clock.segs[segment][1] and source_time < s["end"]), "") or ""
        credit = "  ·  ".join(filter(None,(byline,citation)))
        # The quotation reaches the screen; its byline, stance and citation stay in the record (quoted_source).
        wf1_display.reading_card(P,(fa,fb),line if claim else "“"+line+"”","","",pal,centre=.46)
        # A short opening quotation hands the rest of the sentence back to
        # the ordinary timed captions, even while the quotation stays up.
        quoted_end = fb if complete else min(fb, Clock.f(clock.words[(punctuated[-1] if punctuated else len(phrase))-1]["t1"]))
        if quoted_end > fa:
            reading_spans.append((fa,quoted_end))
        record = dict(report=line, chain=claim) if claim else dict(quote=line)
        coverage_report.setdefault("quoted_source", []).append(dict(record, f=[fa,fb], credit=credit,
                                                                      url=script.get("source_url")))
        return True

    from functools import lru_cache
    @lru_cache(maxsize=8)
    def composite_frame(shot):
        try:
            import cv2
        except ImportError:
            return None
        capture = cv2.VideoCapture(take["path"])
        try:
            capture.set(cv2.CAP_PROP_POS_MSEC, 500*sum(shot))
            ok, frame = capture.read()
            return cv2.resize(frame,(320,180)) if ok else None
        finally:
            capture.release()

    interview_camera = None
    if personal_accounts and not timed_facts and reading.get("authored_shots") and not reading.get("inserts"):
        from wf1_interview_frame import interview_cameras, place
        interview_camera = interview_cameras(take["path"], tuple(tuple(s) for s in reading["authored_shots"]))

    def on_study_reading(frame):
        return any(lo <= frame < hi and not page.get("analogy_step") for lo,hi,page in timed_facts)

    def take_shot(a, b):
        """The take between pictures: each framing on the one who speaks it, cut where the show cut and where the
        speaker changes; the moves inside a framing are the driver's (motivated words, the voice's stress)."""
        if b-a < 2:
            return
        # a section of the past is graded apart, so its edges are real cuts in the take; the payoff and the story turn
        # are not joins of their own (a flash there would land inside a continuous shot: it snaps to a real cut)
        joins = [f for sp in take_past for f in sp]
        # When a full-height crop has no room to tighten, widen the live source into a readable
        # interview panel on one of the director's actual rhetorical turns.
        anchors = sorted(move_frame(coverage,m,FPS,LEAD_F) for m in resolved_moves
                         if m.get("why") and a+2*FPS < move_frame(coverage,m,FPS,LEAD_F) < b-2*FPS)
        panel = ()
        eligible = []
        for pc in pieces:
            start,end=max(a,pc["f"][0]),min(b,pc["f"][1])
            if pc["who"]!="speaker" or end-start<=8*FPS:
                continue
            info=meta[pc["key"]]
            max_width=min(1.,(W/H)/(info["pw"]/info["ph"]))
            turns=[f for f in anchors if start+2*FPS<f<end-2*FPS]
            if turns and any(face[2]>.75*max_width for face in info.get("faces",[])):
                cue=min(turns,key=lambda f:abs(f-(start+end)/2))
                finish=min([end]+[f for f in turns if f>=cue+2*FPS])
                eligible.append((end-start,cue,finish))
        if eligible:
            _,cue,finish=max(eligible)
            panel=(cue,finish)
        authored = reading.get("authored_shots", [])
        reactions = [(word_frame(r["first"]), Clock.f(clock.words[r["last"]]["t1"]))
                     for r in reading.get("reactions", [])]
        layout_edges = [round(t*FPS)+LEAD_F for shot in authored for t in shot]
        if argument:
            layout_edges.extend([word_frame(argument["first"]), word_frame(argument["close"]), argument_end])
        if record_span:
            layout_edges.extend((*record_span, word_frame(record["question"][0])))
        layout_edges.extend(f for start,end,_ in thought_spans for f in (start,end))
        layout_edges.extend(f for span in reactions+returns for f in span)
        layout_edges.extend(f for lo,hi,_ in entries+closing for f in (lo,hi))
        if demo_span:
            layout_edges.extend(demo_span)
        layout_edges.append(turn_f if turn_f is not None else f_last)
        layout_edges.extend(f for span in report_spans for f in span)
        layout_edges.extend(f for lo,hi,_ in gestures for f in (lo,hi))
        if contrast:
            layout_edges.extend(word_frame(contrast[k]) for k in ("item_at","gesture","after"))
            layout_edges.append(contrast_return)
            detail = contrast.get("detail")
            if detail:
                layout_edges.extend((word_frame(detail["first"]), word_frame(detail["last"]+1) or f_end))
        layout_edges.extend(f for lo,hi,_ in study_seats for f in (lo,hi))
        for start, end, dial in instrument_scenes:
            layout_edges.extend((start, end, word_frame(dial["at"]["w"]),
                                 word_frame((dial.get("until") or dial["at"])["w"]+1) or end))
        layout_edges.extend(end for _,end in depth_spans)
        layout_edges.extend(frame for span in case_payoffs for frame in span)
        layout_edges.extend(comparison_landings)
        if tenure_span:
            layout_edges.extend(tenure_span)
        layout_edges.extend(closing_estimates)
        layout_edges.extend(f for start,(end,_,_) in live_beats.items() for f in (start,end))
        layout_edges.extend(f for lo,hi,_ in speakers for f in (lo,hi))
        # Only follow the closing presenter while their tracked face is still on camera.
        tail_frame = None
        if closing and closing[-1][1] >= f_end and meta[pieces[-1]["key"]].get("track"):
            last_sample = meta[pieces[-1]["key"]]["track"][-1][0]
            tail_frame = round(last_sample * FPS) + LEAD_F
            if f_voice_end <= tail_frame < f_end:
                layout_edges.append(tail_frame)
            else:
                tail_frame = None
        edges = sorted({a, b, *(f for f in layout_edges if a < f < b), *[c for c in tcuts + joins + list(panel) if a+3 <= c <= b-3],
                        *(f for span in stacks for f in span[:2] if a < f < b)})
        for fa, fb in zip(edges, edges[1:]):
            k = sum(1 for c in tcuts if c <= (fa+fb)/2)
            t0, t1 = max(fa-LEAD_F,0)/FPS, min(max(fb-LEAD_F,1)/FPS,float(take["dur"]))
            if pieces[k].get("slip"):                    # a framing retimed onto its line plays the talker's own frames
                t0, t1 = t0 + pieces[k]["slip"], min(t1 + pieces[k]["slip"], float(take["dur"]))
            if argument and word_frame(argument["first"]) <= fa < argument_end:
                from scene.motion import fit_panel
                caveat = fa >= word_frame(argument["close"])
                rail = dict(source_ink=[[.12,.625,.88,.65]],caption_baseline=.88) if caveat else {}
                P.page([fa,fb],"#14171B",grain=0,**rail)
                if not caveat:
                    full = [0,0,1,1]
                    box = fit_panel(full,(take["w"],take["h"]),(W,H),[0,.12,1,.50])
                    P.card([fa,fb],pieces[k]["key"],box,crop=full,src=[t0,t1],speaker_panel=True,
                           source_ink=[box],caption_baseline=.88)
                cut_pts.append(fa)
                continue
            if tenure_span and tenure_span[0] <= fa < tenure_span[1]:
                from scene.motion import fit_panel
                full = [0.,0.,1.,1.]
                box = fit_panel(full,(take["w"],take["h"]),(W,H),[0,.09,1,.55])
                P.page([fa,fb],"#14171B",grain=0)
                P.card([fa,fb],pieces[k]["key"],box,crop=full,src=[t0,t1],source_ink=[box],
                       speaker_panel=True,caption_baseline=.89)
                cut_pts.append(fa)
                continue
            if (any(start <= fa < word_frame(p["estimate_landing"]) for start,_,p in timed_facts
                    if p.get("estimate_landing") is not None) and pieces[k]["who"] == "speaker"):
                face = max(meta[pieces[k]["key"]].get("faces",[]),key=lambda r:r[2]*r[3],default=None)
                if face:
                    from scene.motion import fit_panel
                    crop = F.cover_crop(take["w"],take["h"],1.02,(face[0]+face[2]/2,.5),(.5,.5))
                    box = fit_panel(crop,(take["w"],take["h"]),(W,H),[0,.065,1,.63])
                    P.page([fa,fb],"#14171B",grain=0)
                    P.card([fa,fb],pieces[k]["key"],box,crop=crop,src=[t0,t1],speaker_panel=True,
                           source_ink=[box],caption_baseline=.88)
                    continue
            if any(lo <= fa < hi for lo,hi in closing_estimates.items()):
                from scene.motion import fit_panel
                # Let the verdict land on its spoken quantity, with the original
                # shoulders and hands in view and the source running at unit speed.
                box = fit_panel([0,0,1,1], (take["w"],take["h"]), (W,H), [0,.15,1,.67])
                P.page([fa,fb],"#14171B",grain=0)
                P.card([fa,fb],pieces[k]["key"],box,src=[t0,t1],crop=[0,0,1,1],
                       speaker_panel=True,source_ink=[box],caption_baseline=.88)
                continue
            instrument = next((dial for lo,hi,dial in instrument_scenes if lo <= fa < hi), None)
            if instrument:
                active = word_frame(instrument["at"]["w"]) <= fa < (
                    word_frame((instrument.get("until") or instrument["at"])["w"]+1) or f_end)
                portrait = next((r for r in reading.get("speaker_inserts", [])
                                 if r["shot"][0] <= (t0+t1)/2 < r["shot"][1]
                                 and word_frame(r["first"]) <= fa < (word_frame(r["last"]+1) or f_end)), None)
                if portrait or active:
                    from scene.motion import fit_panel
                    from wf1_source_frame import presenter_card
                    tile = portrait["tile"] if portrait else [0,0,1,1]
                    x,y,r,bottom = tile
                    # Leave a small inset inside the documented feed, clear of adjacent webcams.
                    dx,dy = .024*(r-x), .024*(bottom-y)
                    crop = [x+dx, y+dy, r-dx, bottom-dy] if portrait else tile
                    seat = [0,.09,1,.49] if active else [0,.13,1,.73]
                    box = fit_panel(crop,(take["w"],take["h"]),(W,H),seat)
                    P.page([fa,fb],"#152126",grain=0)
                    presenter_card(P,[fa,fb],pieces[k]["key"],box,tile,crop,[t0,t1],sup["work"],sup["ffmpeg"],
                                   decode_region if portrait else None,presenter_insert=True,source_ink=[box],caption_baseline=.88)
                    cut_pts.append(fa)
                    continue
            if contrast and any(lo <= fa < hi for lo,hi in live_example):
                faces = [face["box"] for face in pieces[k]["faces"] if face.get("box")]
                acted.live_picture(P,contrast,word_frame,[fa,fb],[t0,t1],pieces[k]["key"],take,
                                   (W,H),faces,returning=fa >= contrast_return)
                cut_pts.append(fa)
                continue
            on_reporting = reporting_span and reporting_span[0] <= fa < reporting_span[1]
            on_approval = approval_span and approval_span[0] <= fa < approval_span[1]
            on_case = any(lo <= fa < hi for lo,hi in case_payoffs)
            if on_case or on_reporting or on_approval or (demo_span and demo_span[0] <= fa < demo_span[1]):
                from scene.motion import fit_panel
                crop = [0,0,1,1]
                seat = [0,.10,1,.48] if on_case or on_reporting or on_approval else [0,.09,1,.52]
                box = fit_panel(crop, (take["w"],take["h"]), (W,H), seat)
                P.page([fa,fb],"#14171B",grain=0)
                P.card([fa,fb],pieces[k]["key"],box,crop=crop,src=[t0,t1],source_frame=True,
                       source_ink=[box],caption_baseline=.89)
                cut_pts.append(fa)
                continue
            entry = next((r for lo,hi,r in entries if lo <= fa < hi), None)
            if entry:
                P.page([fa,fb], "#14171B", grain=0)
                if entry["reaction"]:
                    from scene.motion import fit_panel
                    box = fit_panel([0,0,1,1], (take["w"],take["h"]), (W,H), [0,.13,1,.47])
                    P.card([fa,fb],pieces[k]["key"],box,src=[t0,t1],crop=[0,0,1,1],caption_baseline=.88)
                wf1_display.reading_card(P,[fa,fb],entry["speaker"],"Speaking off camera","",pal,
                                         centre=.62 if entry["reaction"] else .45, group="incoming-voice")
                continue
            close_crop = next((crop for lo,hi,crop in closing if lo <= fa < hi), None)
            if close_crop and not any(lo <= fa < hi for lo,hi in reactions):
                from scene.motion import fit_panel
                # A fixed square seat shows the same moving face before and after the source-wide cut.
                crop = close_crop
                if tail_frame is not None and fa >= tail_frame:
                    t0 = t1 = last_sample
                box = fit_panel(crop, (take["w"],take["h"]), (W,H), [.02,.16,.98,.73])
                P.page([fa,fb],"#14171B",grain=0)
                P.card([fa,fb],pieces[k]["key"],box,crop=crop,src=[t0,t1],speaker_panel=True,
                       closing_view=True,source_ink=[box],caption_baseline=.88)
                continue
            on_report = any(lo <= fa < hi for lo,hi in report_spans)
            live = next((role for lo,(hi,role,_) in live_beats.items() if lo <= fa < hi), None)
            thought_role = next((role for lo,hi,role in thought_spans if lo <= fa < hi), None)
            # Give the take's measured speaking face the setup and the space above its record.
            in_record = record_span and record_span[0] <= fa < record_span[1]
            if in_record and pieces[k]["who"] == "speaker" and (on_report or fa < word_frame(record["question"][0])):
                from scene.motion import Cam
                info = meta[pieces[k]["key"]]
                if info["faces"]:
                    face = info["faces"][0]
                    split = any(lo <= (t0+t1)/2 < hi for lo,hi in authored)
                    height = .43 if on_report else .55 if split else .79
                    box = [0, .065, 1, .065+height]
                    camera = Cam(info["pw"], info["ph"], W/(height*H), W, info["max_up"])
                    crop = camera.on_face(face[:4], height=.77 if split else .65, eyes=face[4])
                    P.page([fa,fb], "#14171B", grain=0)
                    P.card([fa,fb],pieces[k]["key"],box,crop=crop,src=[t0,t1],source_ink=[box],
                           speaker_panel=True,caption_baseline=.88)
                    cut_pts.append(fa)
                    continue
            gesture = next((step for lo,hi,step in gestures if lo <= fa < hi), None)
            study_crop = next((crop for lo,hi,crop in study_seats if lo <= fa < hi), None)
            if gesture or (study_crop and not on_study_reading(fa)):
                from scene.motion import fit_panel
                crop = study_crop or gesture.get("box")
                if not (isinstance(crop,list) and len(crop)==4 and all(type(v) in (int,float) for v in crop)
                        and 0 <= crop[0] < crop[2] <= 1 and 0 <= crop[1] < crop[3] <= 1):
                    crop = [0,0,1,1]
                box = fit_panel(crop,(take["w"],take["h"]),(W,H),[0,.05,1,.58])
                P.page([fa,fb],"#14171B",grain=0)
                P.card([fa,fb],pieces[k]["key"],box,crop=crop,src=[t0,t1],source_frame=True,
                       source_ink=[box],caption_baseline=.88)
                cut_pts.append(fa)
                continue
            if thought_role == "citation":
                P.page([fa,fb], "#EFE9DD", grain=.015)
                bright.append((fa,fb))
                cut_pts.append(fa)
                continue
            if (thought_role in ("definition","scale","landing","alternative","alternative_detail","payoff")
                    and pieces[k]["who"] == "speaker" and meta[pieces[k]["key"]]["faces"]):
                from scene.motion import Cam
                info = meta[pieces[k]["key"]]
                face = max(info["faces"], key=lambda box:box[2]*box[3])
                height = {"definition":.44, "scale":.45, "landing":.59, "alternative":.64, "alternative_detail":.49, "payoff":.73}[thought_role]
                box = [0,.06,1,.06+height]
                camera = Cam(info["pw"], info["ph"], W/(height*H), W, info["max_up"])
                crop = camera.on_face(face[:4], height=.75, eyes=face[4])
                paper = thought_role in ("landing","alternative_detail")
                if paper:
                    bright.append((fa,fb))
                ground = "#EFE9DD" if paper else "#112D39" if thought_role == "scale" else "#101A22"
                P.page([fa,fb], ground, grain=0)
                P.card([fa,fb],pieces[k]["key"],box,src=[t0,t1],crop=crop,source_ink=[box],
                       speaker_panel=True,caption_baseline=.86)
                cut_pts.append(fa)
                continue
            if any(lo <= fa < hi for lo, hi in phase_spans):
                # Use the original wide frame above the source, including a second participant
                # when the interview cuts to a two-shot. Keep the lower seat for the spoken cue.
                from scene.motion import fit_panel
                box = fit_panel([0,0,1,1], (take["w"],take["h"]), (W,H), [0,.10,1,.49])
                P.page([fa,fb], "#14171B", grain=0)
                P.card([fa,fb],pieces[k]["key"],box,src=[t0,t1],source_ink=[box],
                       speaker_panel=True,caption_baseline=.87)
                cut_pts.append(fa)
                continue
            if any(lo <= fa < hi for lo,hi in publisher_spans):
                # The shot reader selected the speaking face, including its tile in a wide shot.
                from scene.motion import Cam, fit_panel
                info = meta[pieces[k]["key"]]
                face = next(iter(info["faces"]), None)
                box = [.04,.035,.96,.42]
                if any(lo <= fa < hi for lo,hi in credited_spans):
                    box = [.04,F.MARK[3]+.015,.96,.523]
                if face:
                    cam = Cam(info["pw"], info["ph"], .92*W/((box[3]-box[1])*H), .92*W, info["max_up"])
                    crop = cam.on_face(face[:4], height=.64, eyes=face[4])
                else:
                    crop = [0,0,1,1]
                    box = fit_panel(crop,(take["w"],take["h"]),(W,H),box)
                P.page([fa,fb],"#14171B",grain=0)
                P.card([fa,fb],pieces[k]["key"],box,crop=crop,src=[t0,t1],speaker_panel=True,
                       source_ink=[box],caption_baseline=.89)
                cut_pts.append(fa)
                continue
            if any(lo <= fa < hi for lo, hi in dated_spans) and pieces[k]["who"] == "speaker":
                # Keep the full camera height for the gesture, beside the short source reading.
                face = max(meta[pieces[k]["key"]].get("faces", []), key=lambda q: q[2]*q[3], default=None)
                if face and len(tshots[pieces[k]["cut"]].get("faces") or []) <= 1 and not reading.get("inserts"):
                    focus = (face[0] + face[2]/2, .5)
                    box = [0, .025, 1, .515]
                    crop = F.cover_crop(take["w"],take["h"],W/(.49*H),focus,(.5,.5))
                    P.page([fa,fb],"#14171B",grain=0)
                    P.card([fa,fb],pieces[k]["key"],box,crop=crop,src=[t0,t1],speaker_panel=True,
                           source_ink=[box],caption_baseline=.88)
                    cut_pts.append(fa)
                    continue
            if any(lo <= fa < hi and (lo,hi) not in live_citations for lo,hi in source_pages):
                P.page([fa,fb],"#14171B",grain=0)
                cut_pts.append(fa)
                continue
            tile = next((tile for lo,hi,tile in speakers if lo <= fa < hi), None)
            if tile and not live:
                from scene.motion import fit_panel
                from wf1_source_frame import presenter_card
                seat = [0,.04,1,.48] if on_report else [0,.08,1,.82]
                dest = fit_panel(tile,(take['w'],take['h']),(W,H),seat)
                P.page([fa,fb],"#151A20",grain=0)
                presenter_card(P,[fa,fb],pieces[k]['key'],dest,tile,tile,[t0,t1],
                               sup['work'],sup['ffmpeg'],decode_region,presenter_insert=True,source_ink=[dest],caption_baseline=.87)
                cut_pts.append(fa)
                continue
            authored_span = next(((start, end) for start, end in authored if start <= (t0+t1)/2 < end), None)
            close_start = turn_f if turn_f is not None else f_last
            if interview_camera and not on_report:
                piece = pieces[k]
                shot = tshots[piece["cut"]]
                camera = interview_camera(tuple(authored_span or (shot["t0"], shot["t1"])))
                if place(P,[fa,fb],piece["key"],[t0,t1],meta[piece["key"]],camera,(W,H)):
                    cut_pts.append(fa)
                    continue
            closing_speaker = (authored_span and fa >= close_start - FPS
                               and (round(authored_span[0]*FPS)+LEAD_F >= close_start or
                                    round(authored_span[1]*FPS)+LEAD_F >= f_voice_end)
                               and pieces[k]["who"] == "speaker" and meta[pieces[k]["key"]]["faces"]
                               and not any(lo <= fa < hi for lo, hi in reactions))
            comparison_outcome = any(lo <= fa < hi for lo,hi in comparison_landings.items())
            illustrating = any(lo <= fa < hi and p.get("principle_plate") for lo,hi,p in timed_facts)
            if (closing_speaker or comparison_outcome or illustrating) and on_report and not live and meta[pieces[k]["key"]]["faces"]:
                # Keep the citation's reading surface below the live presenter.
                from scene.motion import Cam
                info = meta[pieces[k]["key"]]
                box = [.05, .06, .95, .56] if comparison_outcome else [.05, .10, .95, .47]
                camera = Cam(info["pw"], info["ph"], .90*W/((box[3]-box[1])*H), .90*W, info["max_up"])
                face = max(info["faces"], key=lambda f: f[2]*f[3])
                crop = camera.on_face(face[:4], height=.68)
                P.page([fa,fb], "#14171B", grain=0)
                P.card([fa,fb], pieces[k]["key"], box, crop=crop, src=[t0,t1],
                       speaker_panel=True, source_ink=[box], caption_baseline=.88)
                cut_pts.append(fa)
                continue
            returning = any(lo <= fa < hi for lo,hi in returns)
            if (reading_plan and authored_span and pieces[k]["who"] == "speaker" and not on_report
                    and (closing_speaker or authored_span[0] == 0) and meta[pieces[k]["key"]]["faces"]):
                # In a show's composite, keep the live portrait above a separate caption seat.
                # A portrait cover of the whole landscape would also magnify the show's lower third.
                from scene.motion import fit_panel
                face = meta[pieces[k]["key"]]["faces"][0]
                from scene.continuity import portrait_region
                crop = portrait_region(face, (take["w"],take["h"]), composite_frame(tuple(authored_span)))
                box = fit_panel(crop,(take["w"],take["h"]),(W,H),[0,.08,1,.79])
                P.page([fa,fb],"#14171B",grain=0)
                P.card([fa,fb],pieces[k]["key"],box,crop=crop,src=[t0,t1],speaker_panel=True,
                       source_ink=[box],caption_baseline=.87)
                cut_pts.append(fa)
                continue
            if on_report or returning or (authored_span and not closing_speaker):
                # The source cut is already a composition. Fit all panels and both original
                # credit corners together, with an independent ground for the caption.
                aspect = take["w"]/take["h"]
                max_height, centre = (.38, .29) if on_report else (.70, .46)
                if live == "turn":
                    centre = .43
                width = min(1., max_height * H / W * aspect)
                height = width * W / H / aspect
                box = [.5-width/2, centre-height/2, .5+width/2, centre+height/2]
                P.page([fa,fb],"#14171B",grain=0)
                P.card([fa,fb],pieces[k]["key"],box,src=[t0,t1],crop=[0,0,1,1],
                       source_frame=True,caption_baseline=.88 if on_report else min(.91,box[3]+.10))
                coverage_report.setdefault("authored_source",[]).append(dict(f=[fa,fb],url=script.get("source_url"),
                    publisher=script.get("source_credit"),start=script.get("source_start",0)+t0,box=box))
                cut_pts.append(fa)
                continue
            if pieces[k]["who"] == "listener" and not in_record and quote_panel(fa,fb,t0):
                cut_pts.append(fa)
                continue
            stack = next((span for span in stacks if span[0] <= fa < span[1]), None)
            # the payoff's punch-in is his face full bleed, never a panel of him on a page (17 Dec rating, film 14)
            active_panel = stack or (panel if panel and panel[0] <= fa < panel[1] and not pieces[k].get("punch") else None)
            info = meta[pieces[k]["key"]]
            # A landscape single already in close-up cannot fit shoulders and gestures in
            # the portrait cover. Keep the camera's own composition in a fitted live panel.
            cover = min(1., (W/H) / (info["pw"]/info["ph"]))
            from scene.continuity import tracked_head_span
            head = None if any(lo < fb and fa < hi for lo,hi in depth_spans) else tracked_head_span(info.get("track", []), t0, t1)
            if live_panel(pieces[k], cover, info["faces"], head, active_panel,
                          any(not r.get("episode_excerpt") for r in reading.get("inserts", []))):
                from scene.motion import fit_panel
                face = max(info["faces"], key=lambda f:f[2]*f[3])
                width = min(1., max(cover, 2*face[2]))
                centre = face[0]+face[2]/2
                if head:
                    width = max(width, head[1]-head[0])
                    centre = sum(head)/2
                left = max(0., min(1.-width, centre-width/2))
                full = [left, 0., left+width, 1.]
                box = fit_panel(full, (info["pw"],info["ph"]), (W,H), [0,.10,1,.56 if on_report else .80])
                P.page([fa,fb], "#171B23", "#0D1015", grain=.018)
                P.card([fa,fb], pieces[k]["key"], box, src=[t0,t1], crop=full, source_frame=True,
                       caption_baseline=.87)
                coverage_report.setdefault("speaker_framing",[]).append(dict(f=[fa,fb], source_crop=full))
                cut_pts.append(fa)
                continue
            if active_panel and info.get("faces") and pieces[k]["who"] == "speaker":
                face=max(info["faces"],key=lambda box:box[2]*box[3])
                box = [0.,0.,1.,.73] if stack else [0.,.055,1.,.915]
                asp=(box[2]-box[0])*W/((box[3]-box[1])*H)
                crop=F.cover_crop(info["pw"],info["ph"],asp,(face[0]+face[2]/2,face[1]+face[3]/2),(.5,.5))
                P.page([fa,fb],"#171B23","#0D1015",grain=.018)
                # A short pullback from bleed, then the reverse on the way out.
                # Keep the tracked face at the same horizontal anchor through the move.
                height = box[3] - box[1]
                centre = (box[3] + box[1]) / 2
                first, end = active_panel[:2]
                ramp = min(8, max(1, (end-first-1)//2))
                scale, centres = [], []
                for frame in range(fa, fb):
                    u = min(1., (frame-first)/ramp, (end-1-frame)/ramp)
                    eased = u*u*(3-2*u)
                    scale.append(1 + (1/height-1)*(1-eased))
                    centres.append(.5+(centre-.5)*eased)
                P.card([fa,fb],pieces[k]["key"],box,src=[t0,t1],crop=crop,
                       s=scale,y=centres,speaker_panel=True, **({"panel_type": stack[2]} if stack else {}))
                coverage_report.setdefault("speaker_panels",[]).append(dict(f=[fa,fb],word_frame=first))
                cut_pts.append(fa)
                continue
            if reading.get('inserts') and pieces[k]['who'] == 'speaker':
                from wf1_source_frame import presenter_card, presenter_crop
                height = .76
                framing = presenter_crop(reading['inserts'],pieces[k]['faces'],[t0,t1],W/(H*height))
                if framing:
                    tile,crop = framing
                    # Use the verified webcam tile on the explanation, then cut back to the document.
                    P.page([fa,fb],"#151A20",grain=0)
                    presenter_card(P,[fa,fb],pieces[k]['key'],[0,0,1,height],tile,crop,[t0,t1],
                                   sup['work'],sup['ffmpeg'],decode_region,source_ink=[[0,0,1,height]],caption_baseline=.87)
                    cut_pts.append(fa)
                    continue
            kw = dict(grade=dict(TAKE_PAST)) if any(s0 <= fa < s1 for s0, s1 in take_past) else {}
            prev = P.items[-1] if P.items else None
            if (prev is not None and prev["id"] in drive_ids and prev["pic"] == pieces[k]["key"] and prev["f"][1] == fa
                    and abs(prev["src"][1] - t0) < 1e-3 and set(prev) == {"id","k","f","pic","src",*kw}
                    and prev.get("grade") == kw.get("grade")):
                # A layout edge where this framing's picture does not change (the payoff word, a page that drew
                # elsewhere) is no cut: the running shot continues, so no join and no flash lands inside it.
                prev["f"][1] = fb
                prev["src"][1] = round(max(t1,prev["src"][0]+1/FPS),4)
                continue
            it = P.shot([fa,fb], pieces[k]["key"], None, src=[round(t0,4),round(max(t1,t0+1/FPS),4)], **kw)
            it.pop("crop")
            drive_ids.add(it["id"])
            cut_pts.append(fa)

    # a finish for a section of the story, measured on what is said (spoken time), not on how many pictures it found:
    # a story that is all past keeps its colour (round1 default-design: 11 of 12 films had no section finish)
    spoken_s = [max(clock.segs[i][1] - clock.segs[i][0], 0.0) for i in range(nseg)]
    past_share = sum(spoken_s[i] for i in past if 0 <= i < nseg) / max(sum(spoken_s), 1e-6)
    by_section = 0.0 < past_share <= 0.6
    # with a director the sections it prints in black and white are the mono ones, whatever the style; else the style's rule
    mono_dir = [(a_, min(b_, f_voice_end)) for a_, b_, s_ in secs if str(s_.get("surface")).lower() in ("mono", "gate") and
                min(b_, f_voice_end) - a_ >= 12] if secs else None
    # the take is the interview as it is recorded today: it keeps its own colour, whatever the story tells (9 Dec, Raj
    # Shamani 17: the past grade over 87% of the take passed today's studio off as the first episode)
    take_past = []
    # a found picture takes the past finish only where the story is told in the past AND the picture shows that past
    # (archive, a photograph of the time): a model reads the pictures' provenance against the story (wf1_past)
    import wf1_past
    past_pics = wf1_past.past_pictures(
        script["segments"], sorted(past), [(seg_at(r[0]), r[4]) for r in ins],
        interview={k: script.get(k) for k in ("source_title", "channel", "upload_date", "title") if script.get(k)},
        cache_dir=sup["work"]) if past and ins else {}

    def is_mono(f0, rec=None):
        if not (seg_at(f0) in past and rec is not None and past_pics.get(rec.get("path")) is True):
            return False
        if mono_dir is not None:
            return st["mono"] == "all" or any(a_ <= f0 < b_ for a_, b_ in mono_dir)
        return st["mono"] in ("all", "past")

    def note(f0, f1, kind, name, rec, mode):
        # origin: the candidate this picture is (a copy the check cut clear of another editor's text is placed under a
        # new path). The composed review's findings are keyed on it, so its repair reaches the candidate the next build
        # proposes (adversarial review, 20 Nov: findings keyed on the cleared path never matched and the short was lost).
        origin = rec.get("document_origin") or (rec.get("text_cleared") or {}).get("from_path") or rec["path"]
        P.pictures.append(dict(f=[f0, f1], visible_f=[f0, rec.get("audit_until", f1)], kind=kind, name=name, path=rec["path"], origin=origin,
                               shows=rec.get("shows"), mode=mode, pic=keys[rec["path"]], source_slice=rec.get("src"),
                               window=rec.get("window"), claim=rec.get("claim"), example=rec.get("example"), clause=rec.get("clause"), clause_t=rec.get("clause_t"), fit=rec.get("fit"),
                               reframed=bool(rec.get("reframe")), attribution=rec.get("attribution"), name_super=rec.get("name_super"),
                               **{k:rec[k] for k in ("action_box","action_end","action_caption","approved_crop") if k in rec},
                               w=rec.get("w"), h=rec.get("h"), upscaled_from=rec.get("upscaled_from"), rung=rec.get("rung"),
                               how=rec.get("how"), source_size=rec.get("source_size"),
                               illustration=rec.get('illustration'), source_evidence=rec.get('source') or dict(url=rec.get('page'),title=rec.get('title'),channel=rec.get('credit')),
                               finish="black and white" if is_mono(f0, rec) else None, motion_p90=rec.get('placed_motion_p90'),
                               verified_motion=rec.get('verified_motion') is True,
                               source=(rec.get("source") or {}).get("url") if kind == "clip" else rec.get("page"), time_range=rec.get("time_range")))

        if rec.get("fresh_of") and (not rec.get("text_cleared") or rec.get("fresh_candidate")):
            # Restore the original freshly cut media, including its own dimensions,
            # before running a new placement check or text-clearing pass.
            saved = dict(rec)
            if rec.get("text_cleared"):
                saved = dict(rec["fresh_candidate"])
            P.pictures[-1]["fresh_clip"] = saved

    def settle_push(n, land=0.035, push=0.04):
        return [r4(1.0 + land - land * smooth(q / 7.0)) if q < 8 else r4(1.0 + push * (q - 8) / max(n - 9, 1)) for q in range(n)]

    def card_crop(rec, kind, asp):
        """The part of a picture a card of this shape shows, round its people."""
        pw_, ph_ = float(rec.get("w") or W), float(rec.get("h") or H)
        if kind == "clip":
            rw, rh = min(asp * ph_ / pw_, 1.0), min(pw_ / (asp * ph_), 1.0)
            fs_ = rec.get("faces") or []
            cx = 0.5
            if fs_:
                big = max(fs_, key=lambda q: (q["box"][2] - q["box"][0]) * (q["box"][3] - q["box"][1]))
                cx = (big["box"][0] + big["box"][2]) / 2
            x0 = min(max(cx - rw / 2, 0.0), 1.0 - rw)
            y0 = min(max(0.42 - rh / 2, 0.0), 1.0 - rh)
            return [r4(x0), r4(y0), r4(x0 + rw), r4(y0 + rh)]
        (fx, fy), _ = F.focus_of(rec)
        return F.cover_crop(pw_, ph_, asp, (fx, fy), (0.5, 0.42))

    def bed_of(f0, f1, key, kind, rec, mono):
        """The picture itself out of focus and dim, filling the phone: what a window or a print stands on."""
        pw_, ph_ = float(rec.get("w") or W), float(rec.get("h") or H)
        kw = dict(blur=26, grade=dict(DIM))
        if kind == "clip":
            kw["src"] = list(rec["src"])
        if mono:
            kw["look"] = "mono_silver"
        P.shot([f0, f1], key, F.cover_crop(pw_, ph_, W / H, (0.5, 0.45), (0.5, 0.40)), **kw)

    def window(f0, f1, kind, name, rec, key, source_ink=()):
        # A verified action's row already ends where the action ends (wf1_coverage.action_holds); the take returns
        # after it, and the row's credits end with it.
        n = f1 - f0
        mono = is_mono(f0, rec)
        evidence = bool(source_ink or rec.get("action_box") or rec.get("attribution") or rec.get("reframe") or rec.get("full_source") or archive_event(rec)) or rec.get("provider") == "primary-document"
        if evidence:
            P.page([f0, f1], "#171B23", "#0D1015", grain=.018)
        else:
            bed_of(f0, f1, key, kind, rec, mono)
        x0, y0, x1, y1 = WINDOW_BOX
        aspect = float(rec.get("w") or W) / float(rec.get("h") or H)
        height = min(y1-y0, (x1-x0)*W/H/aspect)
        width = height*H/W*aspect
        cx, cy = (x0+x1)/2, (y0+y1)/2
        x0, x1, y0, y1 = cx-width/2, cx+width/2, cy-height/2, cy+height/2
        asp = (x1 - x0) * W / ((y1 - y0) * H)
        kw = dict(z=1, s=1.0, crop=[0.0, 0.0, 1.0, 1.0], radius=0.010, op=[min(1.0, 0.5 + 0.25 * q) for q in range(n)],
                  shadow=dict(a=0.55, blur=0.03, dx=0, dy=0.012))
        if evidence:
            # The source's labels and fine print belong together on the evidence card.
            kw["source_ink"] = [[x0, y0, x1, y1]]
        if kind == "clip":
            kw["src"] = list(rec["src"])
        if mono:
            kw["look"] = "mono_silver"
        from wf1_documents import valid_detail
        detail = rec.get("action_box")
        checked_crop = rec.get("approved_crop")
        dialog = None
        if (kind == "clip" and valid_detail(detail) and not rec.get("full_source")
                and archive_credit(rec, d.get("archive_credits") or {}) and rec.get("action_caption")
                and not any(r.get("window") == rec.get("window") and r.get("path") == rec["path"]
                            for r in d.get("reframe", []) if isinstance(r, dict))):
            from scene.continuity import enclosing_window
            dialog = enclosing_window(rec["path"], sum(rec["src"])/2, detail)
        if dialog or ((valid_detail(detail) or valid_detail(checked_crop)) and not rec.get("reframe")):
            from scene.motion import fit_panel
            # The frame reader located the action on these same moving source pixels.
            crop = list(dialog or checked_crop or detail)
            if not dialog and not checked_crop and rec.get("action_caption"):
                # Include the adjacent changing rows when the result is a single line of UI.
                pad = .04*(crop[2]-crop[0])
                crop[0], crop[2] = max(0.,crop[0]-pad), min(1.,crop[2]+pad)
                height = min(1., max(crop[3]-crop[1], (crop[2]-crop[0])*aspect/1.6))
                top = max(0., min(1.-height, (crop[1]+crop[3]-height)/2))
                crop[1], crop[3] = top, top+height
            x0,y0,x1,y1 = fit_panel(crop,(rec["w"],rec["h"]),(W,H),WINDOW_BOX)
            kw.update(crop=crop, source_ink=[[x0,y0,x1,y1]])
        projection = None
        if kind == "clip" and evidence and not (dialog or detail or rec.get("full_source")):
            from scene.continuity import projection_at
            projection = projection_at(rec["path"],sum(rec["src"])/2)
            if projection and checked_crop and checked_crop not in ([0,0,1,1],projection[0]):
                projection = None
            if projection:
                from scene.motion import fit_panel
                crop, gamma = projection
                x0,y0,x1,y1 = fit_panel(crop,(rec["w"],rec["h"]),(W,H),[.02,.15,.98,.55])
                kw.update(crop=crop,source_ink=[[x0,y0,x1,y1]],grade=dict(gamma=gamma),
                          look=None,op=[1.]*n)
        if kind == "photo" and n > FPS:
            kw["s"] = [r4(.94 + .06 * smooth(j / (n - 1))) for j in range(n)]
        P.card([f0, f1], key, [x0, y0, x1, y1], **kw)
        note(f0, f1, kind, name, rec, "window")
        P.pictures[-1]["source_crop"] = kw["crop"]
        if projection:
            P.pictures[-1]["projection"] = dict(crop=projection[0],gamma=projection[1])
        if dialog:
            P.pictures[-1]["dialog_crop"] = dialog

    def document(f0, f1, kind, name, rec, key):
        from scene.motion import fit_panel
        from wf1_documents import recorded_detail, valid_detail

        span = [f0, f1]
        size = (rec["w"], rec["h"])
        literal = rec.get("attribution") or ""
        detail = (rec.get("document") or {}).get("detail")
        figure = valid_detail(detail)
        if not figure and not rec.get("reframe"):
            detail = recorded_detail(rec["path"], literal)
        P.page(span, "#171B23", "#0D1015", grain=.018)

        def view(crop, seat, during, **kw):
            box = fit_panel(crop, size, (W, H), seat)
            P.card(during, key, box, crop=crop, source_ink=[box], caption_baseline=.88, **kw)

        full = [0., 0., 1., 1.]
        crop = detail if figure and not rec.get("reframe") else full
        result_start = f0
        route_example = next((p for a,b,p in timed_facts if p.get("route_example") and a < f1 and f0 < b
                              and p["facts"][0]["source"].get("url") == rec.get("page")), None)
        if route_example and not rec.get("reframe") and figure:
            # The actual request occupies one detail seat while the same camera clock
            # continues above it. The receiving teams belong to the speaker's diagram.
            source_box = fit_panel(full,(take["w"],take["h"]),(W,H),[0,.095,1,.41])
            src = [max(0,(f-LEAD_F)/FPS) for f in span]
            P.card(span,pieces[0]["key"],source_box,crop=full,src=src,source_ink=[source_box],caption_baseline=.88)
            view(crop,[.045,.416,.955,.524],span,document_excerpt=True,look=None,grade=dict(gain=1.))
        elif figure or rec.get("reframe"):
            from scene.motion import document_figure, contextual_detail
            below = .50 if any(lo < f1 and f0 < hi for lo,hi in report_spans) else .79
            reference = rec.get("example") or {}
            figure_url = reference.get("figure_url")
            example = (figure_url == (rec.get("document") or {}).get("url") if figure_url else
                       bool(reference.get("source")) and reference["source"].split("#")[0] == (rec.get("page") or "").split("#")[0])
            top = .20 if example or (principle and rec.get("page") == principle.get("cover_source")) else .15  # the fixed brand ends at .182
            if example:
                below = min(.79, below+.04)
                crop = contextual_detail(crop, size, (W,H), bottom=below, top=top)
            box = document_figure(crop, size, (W,H), bottom=below, top=top)
            grade = dict(look=None, grade=dict(gain=1.)) if example else {}
            if example and figure and not rec.get("reframe") and f1-f0 >= 3*FPS:
                from wf1_documents import uncropped_image
                overview = uncropped_image(rec)
                if overview["path"] != rec["path"]:
                    # Establish the actual application, then read the selected answer at full width.
                    overview_key = P.image(asset_id("p", overview), overview)
                    result_start += FPS
                    seat = document_figure(full, (overview["w"],overview["h"]), (W,H), bottom=below, top=top)
                    P.card([f0,result_start], overview_key, seat, crop=full, source_ink=[seat],
                           document_excerpt=True, caption_baseline=.88, **grade)
            P.card([result_start,f1], key, box, crop=crop, source_ink=[box], caption_baseline=.88,
                   document_excerpt=True, **grade)
        elif detail:
            # Legacy OCR supplies the heading alone. Keep the artifact that gives that label meaning.
            view(full, [.055,.15,.945,.30], span)
            half = min(.445,(detail[2]-detail[0])*size[0]/360)
            view(detail,[.5-half,.31,.5+half,.50],span,document_excerpt=True)
        elif literal:
            view(full, [.055, .16, .945, .37], span)
            wf1_display.reading_card(P, span, literal, "", "", pal, centre=.43, max_height=.13, group="excerpt")
        else:
            view(full, [.055, .198, .945, .48], span)
        note(f0, f1, kind, name, rec, "document")
        P.pictures[-1].update(source_crop=crop, document=rec.get("document"), excerpt_crop=detail)
        if result_start > f0:
            P.pictures[-1]["overview"] = dict(f=[f0,result_start], pic=overview_key, path=overview["path"], crop=full)

    def bleed(f0, f1, kind, name, rec, key):
        source_ink = clipped_source_ink(rec) if kind == "clip" else []
        if rec.get("action_box") or rec.get("reframe") or rec.get("full_source") or rec.get("provider") == "primary-document" or source_ink or archive_event(rec) or (rec.get("attribution") and rec.get("verified_motion") is False):
            return window(f0, f1, kind, name, rec, key, source_ink)             # the approved document crop is already the editorial rectangle
        bal = None if is_mono(f0, rec) else clip_balance(take.get("still"), rec.get("still") if kind == "clip" else rec.get("path"))
        gk = dict(grade=bal) if bal else {}               # matched to the take it cuts against, part of the way (round1 colour)
        if kind == "clip":                                   # moving footage fills the phone, whatever its size (fill_size)
            it = P.shot([f0, f1], key, None, src=list(rec["src"]), **gk)
            it.pop("crop")
            meta[key] = clip_meta(rec)
            # A clip's own subject motion (a gesturing speaker, a basketball game) is not a cut that travels: marked
            # `moving`, every plain cut between clips took a sound (owner, 20 Nov: "the SFX is really not related at
            # all"). A cut sounds when the picture itself travels (a whip's blur, a camera move, a flash frame).
        else:
            (fx, fy), _ = F.focus_of(rec)
            it = P.shot([f0, f1], key, F.cover_crop(rec["w"], rec["h"], W / H, (fx, fy), (0.5, 0.40)), **gk)
            if key not in meta:
                m = dict(pw=int(rec["w"]), ph=int(rec["h"]), faces=[f for f in F.face_meta(rec) if f[3] * rec["h"] >= 60],
                         max_up=1.0 if rec.get("reframe") else F.MAX_UP)      # framed again: no push into the face it cut
                if not m["faces"]:
                    try:
                        import numpy as np
                        from PIL import Image
                        pace, _, _ = F._engines()
                        with Image.open(rec["path"]) as im_:
                            m["regions"] = pace.regions_of(np.asarray(im_.convert("L")), n=3, size=0.5)
                    except Exception:  # noqa: BLE001 - no regions: the picture's own thirds
                        pass
                meta[key] = m
        drive_ids.add(it["id"])
        if is_mono(f0, rec):
            mono_spans.append((f0, f1))
        if seat_luma(rec, kind, cap_y - 0.06, cap_y + 0.02) > 0.6:      # a bright ground under the seat: dark ink while it is up
            bright.append((f0, f1))
        note(f0, f1, kind, name, rec, "bleed")

    def prints(run):
        """One readable print at a time; prior UI/document detail cannot occlude it."""
        for q, k in enumerate(run):
            f0, f1, kind, name, rec = ins[k]
            if kind == "clip" or rec.get('provider') in ('interview-frame', 'primary-document'):
                continue                                     # composed in its own layout below
            key = keys[rec["path"]]
            bed_of(f0, f1, key, kind, rec, is_mono(f0, rec))
            aspect = float(rec.get("w") or W)/float(rec.get("h") or H)
            width = .91
            height = min(.38, width*W/H/aspect)
            width = height*H/W*aspect
            cx,cy=.5,.40
            n=f1-f0
            kw=dict(z=1,rot=(-.7 if q%2 else .7),crop=[0,0,1,1],radius=.006,
                    s=[r4(1+.025*(1-smooth(min(j/6,1)))) for j in range(n)],
                    shadow=dict(a=.62,blur=.03,dx=.004,dy=.014))
            if kind=="clip":kw['src']=list(rec['src'])
            if is_mono(f0, rec):kw['look']='mono_silver'
            P.card([f0,f1],key,[cx-width/2,cy-height/2,cx+width/2,cy+height/2],**kw)
            note(f0,f1,kind,name,rec,"print")

    document_pics = set()
    archive_labels = d.get("archive_credits") or {}
    pos, labelled, labels, flashes = 0, set(), [], []
    from scene.text_layout import shared_source_credits
    views = []
    for a,b,kind,name,rec in ins:
        src = rec.get("source") or {}
        url = src.get("url")
        page = next((p for lo,hi,p in timed_facts if lo <= a and b <= hi and any(
            url in (fact.get("also_sources") or []) or url == fact["source"].get("url")
            for fact in p["facts"])), None)
        credit = archive_credit(rec, archive_labels)
        if kind == "clip" and url and credit.get("label") and not credit.get("credit"):
            views.append((a,b,(url,credit["label"]),src.get("channel"),credit["label"]))
            continue
        if kind == "clip" and url and page and src.get("channel") and not credit.get("credit"):
            views.append((a,b,(url,rec.get("window"),page["first"],page["last"]),src["channel"],credit.get("label")))
    shared_credits = shared_source_credits(views)
    for lo,hi,credit in shared_credits:
        archived = any(archive_credit(r[4],archive_labels).get("label") == credit for r in ins if r[0] == lo)
        wf1_display.reading_card(P,[lo,hi],"","",credit,pal,centre=.64 if archived else .12,
                                 group="archive-credit" if archived else "figure-credit")
    runs = _runs(ins)
    layouts_used = []
    for run in runs:
        r0, r1 = ins[run[0]][0], ins[run[-1]][1]
        take_shot(pos, r0)
        lay = layout_at(r0)
        layouts_used.append(lay)
        if lay == "prints":
            prints(run)
        for k in run:
            f0, f1, kind, name, rec = ins[k]
            if rec.get("publication"):
                from scene.motion import fit_panel
                span = [f0,f1]
                full = [0,0,1,1]
                box = fit_panel(full,(rec["w"],rec["h"]),(W,H),[.055,.19,.945,.68])
                P.page(span,"#14171B",grain=0)
                P.card(span,keys[rec["path"]],box,crop=full,source_ink=[box],document_excerpt=True,caption_baseline=.88)
                credit = rec["publication"]
                wf1_display.reading_card(P,span,"","",credit["publisher"]+" · "+credit["publication_date"],
                                         pal,centre=.72,max_height=.08,group="publication-credit")
                note(f0,f1,kind,name,rec,"document")
                P.pictures[-1].update(publication=credit,document=rec["document"],source_crop=full,selected_archive_view=True)
                document_pics.add(keys[rec["path"]])
                cut_pts.append(f0)
                continue
            if rec.get("spoken_reading"):
                span = [f0,f1]
                wf1_evidence_reading.compose(P,span,keys[rec["path"]],rec,pal,(W,H))
                # A typeset source history is credited in display_facts. Only a drawn
                # publisher image has pixels for downstream placement and palette use.
                if not rec["spoken_reading"]["history"]:
                    note(f0,f1,kind,name,rec,"document")
                    P.pictures[-1].update(document=rec["document"], reading=rec["spoken_reading"],
                                          source_crop=rec["action_box"], excerpt_crop=rec["mark_box"])
                cut_pts.append(f0)
                continue
            if rec.get("field_example"):
                from scene.motion import fit_panel
                example = rec["field_example"]
                span = [f0,f1]
                crop = example.get("crop") or rec.get("action_box") or [0,0,1,1]
                # A previous crop can identify this same source with different geometry.
                # Keep the new readable excerpt unless that exact placement needs widening.
                origin = rec.get("document_origin") or (rec.get("text_cleared") or {}).get("from_path") or rec["path"]
                if any(isinstance(r,dict) and (r.get("origin") or r.get("path")) == origin
                       and r.get("window") == rec.get("window") and r.get("f") == span
                       and r.get("source_slice") == rec.get("src") and r.get("source_crop") == crop
                       for r in d.get("reframe") or []):
                    crop = [0,0,1,1]
                P.page(span,"#171B23","#0D1015",grain=.012)
                size = (rec["w"], rec["h"])
                key = keys[rec["path"]]
                if kind == "clip" and crop != [0,0,1,1]:
                    # The listing scrolls off the screen. Keep that motion above a stable excerpt
                    # of the exact frame the reader cited, rather than cropping a different link.
                    from PIL import Image
                    still = wf1_field_report.sample(rec, sup["work"], sup["ffmpeg"])
                    with Image.open(still) as im:
                        width,height = im.size
                    detail = P.image(asset_id("p",dict(path=still)),dict(path=still,w=width,h=height))
                    full = [0,0,1,1]
                    context_box = fit_panel(full,size,(W,H),[.04,.15,.96,.43])
                    P.card(span,key,context_box,crop=full,src=rec["src"],source_ink=[context_box],caption_baseline=.88)
                    box = fit_panel(crop,size,(W,H),[.04,.44,.96,.57])
                    P.card(span,detail,box,crop=crop,source_ink=[box],caption_baseline=.88)
                else:
                    box = fit_panel(crop,size,(W,H),[.04,.18,.96,.54])
                    P.card(span,key,box,crop=crop,source_ink=[box],caption_baseline=.88,
                           **({"src":rec["src"]} if kind=="clip" else {}))
                publisher = (rec.get("source") or {}).get("channel") or rec.get("credit") or name
                source = " · ".join(dict.fromkeys(filter(None,(publisher,example.get("source_label")))))
                wf1_display.reading_card(P,span,example["body"],"Example · "+example["title"],source,
                                         pal,centre=.684,max_height=.20,group="source-example")
                note(f0,f1,kind,name,rec,"document" if rec.get("document") else "window")
                P.pictures[-1].update(source_crop=crop,field_example=example)
                if rec.get("document"):
                    document_pics.add(keys[rec["path"]])
                    P.pictures[-1]["document"] = rec["document"]
                cut_pts.append(f0)
                P.events.append(f0)
                continue
            if rec.get("provider") == "publisher-demo":
                from scene.motion import fit_panel
                span = [f0,f1]
                crop = [0,0,1,1]
                box = fit_panel(crop,(rec["w"],rec["h"]),(W,H),[.015,.06,.985,.51])
                P.page(span,"#14171B",grain=0)
                P.card(span,keys[rec["path"]],box,crop=crop,src=rec["src"],source_ink=[box],caption_baseline=.89)
                note(f0,f1,kind,name,rec,"publisher-demo")
                cut_pts.append(f0)
                continue
            if rec.get('provider') == 'interview-frame':
                from wf1_source_frame import compose
                key = keys[rec["path"]]
                edges = sorted({f0,f1,*(f for span in report_spans for f in span if f0<f<f1)})
                for fa,fb in zip(edges,edges[1:]):
                    src = [max(0,(f-LEAD_F)/FPS) for f in (fa,fb)]
                    compose(P,[fa,fb],rec,key,pieces[0]["key"],src,W,H,sup["work"],sup["ffmpeg"],decode_region,
                            report=any(lo<=fa<hi for lo,hi in report_spans))
                if rec.get("demonstration"):
                    credit = " · ".join(filter(None,(demo.get("speaker"),rec["source"].get("channel"))))
                    wf1_display.reading_card(P,[f0,f1],"","",credit,pal,centre=.821,max_height=.052,
                                             group="episode-credit")
                if rec.get("episode_excerpt"):
                    lo,hi = rec["episode_excerpt"]
                    credit = " · ".join(filter(None,(rec["source"]["channel"], f"{lo}–{hi} s")))
                    action = rec["source"].get("action") or ""
                    wf1_display.reading_card(P, [f0,f1], "", action, credit, pal, centre=.248, group="episode-credit")
                note(f0,f1,kind,name,rec,"source-insert")
                P.pictures[-1].update(source_crop=rec["box"],source_slot=rec["source_slot"])
            elif rec.get("provider") == "primary-document":
                document(f0, f1, kind, name, rec, keys[rec["path"]])
                document_pics.add(keys[rec["path"]])
                figure = (rec.get("example") or {}).get("figure_url")
                if figure and figure == (rec.get("document") or {}).get("url"):
                    P.pictures[-1]["selected_archive_view"] = True
            elif any(page.get("scope_cue") and a < f1 and f0 < b for a,b,page in timed_facts):
                from scene.motion import fit_panel
                size = rec["w"],rec["h"]
                box = fit_panel([0,0,1,1],size,(W,H),[0,.09,1,.49])
                P.page([f0,f1],"#14171B",grain=0)
                P.card([f0,f1],keys[rec["path"]],box,crop=[0,0,1,1],source_ink=[box],
                       **({"src":rec["src"]} if kind=="clip" else {}))
                note(f0,f1,kind,name,rec,"window")
                source = rec.get("source") or {}
                credit = " · ".join(dict.fromkeys(filter(None,(rec.get("name_super") or name,source.get("channel")))))
                if credit:
                    labels.append((f0,f1,credit,keys[rec["path"]]))
                cut_pts.append(f0)
                P.events.append(f0)
                continue
            elif lay == "bleed" or kind == "clip":
                bleed(f0, f1, kind, name, rec, keys[rec["path"]])
            elif lay == "window":
                window(f0, f1, kind, name, rec, keys[rec["path"]])
            cut_pts.append(f0)
            P.events.append(f0)
            label = rec.get("name_super") or (rec.get("attribution") if d.get("labels") else None)
            placed_credit = archive_credit(rec, archive_labels)
            if rec.get("film_example"):
                placed_credit = dict(placed_credit or {}, label="Film example · "+rec["film_example"])
            if placed_credit:
                P.pictures[-1]["archive_credit"] = placed_credit
            if placed_credit and placed_credit.get("credit"):
                i = rec.get("window")
                if isinstance(i, int) and any(rec["path"] in group for group in coverage["windows"][i].get("archive_views", [])):
                    P.pictures[-1]["selected_archive_view"] = True
                wf1_display.reading_card(P, [f0,f1], "", placed_credit["label"], placed_credit["credit"],
                                         pal, centre=.68, group="archive-credit")
                continue
            if any(lo <= f0 and f1 <= hi for lo,hi,_ in shared_credits):
                continue
            if rec.get("provider") == "primary-document":
                # The figure and the supporting statement may have different sources.
                urls = {url.split("#")[0] for url in (rec.get("page"), rec.get("url")) if url}
                credited = [(a, b) for a, b, page in timed_facts
                            if any((fact["source"].get("url") or "").split("#")[0] in urls
                                   for fact in page["facts"])]
                from wf1_documents import screen_credit
                credit = placed_credit["label"] if placed_credit else (rec.get("example") or {}).get("credit") or screen_credit(rec)
                if (rec.get("example") or {}).get("figure_url") and credit:
                    wf1_display.reading_card(P,[f0,f1],"","",credit,pal,centre=.72,group="publication")
                    continue
                if credit:
                    intervals, _ = _director().hold_take([ins[k]], credited, min_f=14)
                    labels.extend((lo, hi, credit, keys[rec["path"]]) for lo, hi, *_ in intervals)
                continue
            event=placed_credit["label"] if placed_credit else archive_event(rec)
            if event:
                label=" · ".join(s for s in (rec.get("name_super"),event) if s)
                labels.append((f0,f1,label,keys[rec["path"]]))
                continue
            source_url = (rec.get("source") or {}).get("url") or rec.get("page")
            if (rec.get("attribution") or rec.get("action_caption")) and (rec.get("reframe") or rec.get("action_box")) and not label:
                publisher = (rec.get("source") or {}).get("channel")
                label = " · ".join(filter(None,(rec.get("action_caption") or rec.get("attribution"),publisher)))
            if rec.get("action_box") and label:
                wf1_display.reading_card(P, [f0,f1], "", "", label, pal, centre=.12, group="figure-credit")
                continue
            if source_url and label and label not in labelled and f1 - f0 >= 16:
                labelled.add(label)
                labels.append((f0 + 2, min(f1, f0 + int(2.4 * FPS)), label, keys[rec["path"]]))
        if st["flash"] == "runs" and not dr and (not flashes or r0 - flashes[-1] >= 4 * FPS):      # the projector catches: into a run of archive
            flashes.append(r0)
        pos = r1
    take_shot(pos, f_end)
    if st["flash"] == "turn" and turn_f is not None and not dr:        # with a director its asks place every flash
        # the payoff's own cut, nearest its first word, among the film's real cuts (every picture's and every take
        # framing's first frame: the punch-in where it opens, else a picture cut a second either side of it); never a
        # frame inside a continuous shot
        cuts_near = [f for f in set(cut_pts) if abs(f - turn_f) <= FPS and 0 < f < f_end]
        if cuts_near:
            flashes.append(min(cuts_near, key=lambda f: (abs(f - turn_f), f)))
    real_cuts = sorted({f for f in cut_pts if 0 < f < f_end})

    def on_cut(f):
        """The real cut nearest f within a second (a flash never lands inside a continuous shot), else None."""
        near = [c for c in real_cuts if abs(c - f) <= FPS]
        return min(near, key=lambda c: (abs(c - f), c)) if near else None
    if st["flash"] == "turn" and story_turn_f is not None and not dr:
        sf = on_cut(story_turn_f)                            # where the story turns: a landing the sound's turn hit and the drop answer
        if sf is not None and all(abs(sf - f) >= 2 * FPS for f in flashes):
            flashes.append(sf)
    for a_, _b in (take_past[:2] if not dr else []):        # into a section of the past, on the take's join
        pf = on_cut(a_)
        if pf is not None and pf > FPS and all(abs(pf - f) >= 2 * FPS for f in flashes):
            flashes.append(pf)
    flashes = sorted(set(flashes))
    for f in flashes:
        if 0 < f < f_end - 3:
            P.flash([f, f + 2], mode="fill", c="#FFFFFF", a=[0.62, 0.22])
            P.events.append(f)
    # ---- Opening speech owns the caption seat; headlines are delivery metadata.
    _, _, bake = F._engines()
    shown = []

    def cased(t):
        return t.upper() if st["upper"] else t

    def land(a, b, text, vk, y, ink, delay=0, stroke="#0B0A09", on=None, **attrs):
        n = b - a
        kk = min(int(bake.BOUNCE["n"]), n)
        ys = [r4(y + float(q)) for q in bake.bounce(kk, rest=0.0)] + [r4(y)] * (n - kk)
        bl = [round(float(q), 3) for q in bake.bounce_blur(kk)] + [0.0] * (n - kk)
        P.word([a + delay, b], text, vk, 0.5, ys[delay:] if delay else ys, ink, [min(1.0, (q + 1) / 2) for q in range(n - delay)],
               align="c", z=8, blur=bl[delay:] if delay else bl, role="big", stroke=dict(w=3.0, c=stroke), on=a if on is None else on, **attrs)

    def ground_at(f, y0, y1):
        """The tone (0..1) of the picture up at frame f, under the band y0-y1 of the frame."""
        for f0, f1, kind, _n, rec in ins:
            if f0 <= f < f1:
                g = seat_luma(rec, kind, y0, y1)
                return g if layout_at(f0) == "bleed" or kind == "clip" else g * DIM["gain"]
        return seat_luma(dict(still=take.get("still")), "clip", y0, y1) if take.get("still") else 0.0

    # ---- the words that carry the story, large, each on the word that says it; never two inside two seconds. Typeset by
    # the job each does (display_rows): at least 1.6x the caption, on a seat of their own above the caption's, a long
    # phrase as a two-size stack round its key word, a contrast on a bar; ink chosen by the contrast measured on the
    # ground under the block (round1 default-design)
    # The direction ranks its proposals best first, with alternates: the film lands the first DISPLAY_MOST that fit its
    # timing (a word too early, too close to another or too short to hold gives its place to the next), so a film
    # never loses its display words to timing. A long phrase is stacked (display_rows), never skipped for its length.
    omit = []
    device_omit = []                                     # caption words a palette device draws itself (laid at the render)
    devices = []                                         # the palette's asks: rows whose type performs (laid at the render, chain.alien_bank)
    # An attributed claim carries the reading on the ground below its source picture.
    fact_pages = []
    if tenure:
        a,b = tenure_span
        change = word_frame(tenure["change"])
        age_onset = word_frame(tenure["first"])
        for lo,hi,body in ((a,age_onset,""),(age_onset,change,tenure["left"]),
                           (change,b,tenure["left"]+"  /  "+tenure["right"])):
            if hi <= lo:
                continue
            wf1_display.reading_card(P,[lo,hi],body,tenure["speaker"]+" · Age comparison","",pal,
                                     centre=.64,max_height=.20,group="comparison-age")
    if contrast:
        acted.draw(P,contrast,word_frame,contrast_span[1],contrast_return,pal,W)
        for a,b,entry in contrast_entries:
            P.word([a,b],entry["speaker"],"cap",.5,.78,pal["ink"],align="c",role="graphic",
                   text_group="incoming-speaker")
        fact_pages.append(dict(first=contrast["first"], last=contrast["last"], f=list(contrast_span),
                               acted_contrast=contrast, facts=[dict(value=contrast["item"],
                               source=dict(url=script.get("source_url")))]))
    if approval:
        a,b = approval_span
        wf1_approval.draw(P,approval,word_frame,b,pal,W)
        fact_pages.append(dict(first=approval["first"],last=approval["last"],f=[a,b],
                               approval_example=approval, facts=[dict(value=approval["job"],
                               relation="Illustration", source=dict(url=script.get("source_url")))]))
    if reporting:
        a,b = reporting_span
        wf1_reporting.draw(P,a,b,reporting,word_frame,pal,W,H)
        fact_pages.append(dict(first=reporting["first"], last=reporting["last"], f=[a,b],
                               reporting_example=reporting, facts=[dict(value=reporting["finding"],
                               attribution=reporting["speaker"], source=dict(url=script.get("source_url")))]))
    for lo,hi,rec in readings:
        read = rec["spoken_reading"]
        if read.get("job") and read["intro"] < lo:
            wf1_display.reading_card(P,[read["intro"],lo],read["job"],rec.get("name") or rec.get("credit"),"",pal,
                                     centre=.65,max_height=.17,group="review-job")
        sources = [row["source"] for row in read["history"]]
        statement = " · ".join(row["stamp"]+" "+row["label"] for row in read["history"]) or read["text"]
        fact = dict(value=statement,statement=statement,relation="Example",example=True,
                    source=dict(url=rec["page"],publisher=rec.get("credit")),supporting_sources=sources)
        fact_pages.append(dict(first=read["first"],last=read["last"],f=[lo,hi],facts=[fact]))

    for start,end,dial in instrument_scenes:
        cue = word_frame(dial["at"]["w"])
        finish = min(cue, start + 3*FPS)
        if finish > start:
            origin = script.get("source_start", 0) + (start-LEAD_F)/FPS
            speaker = next((t["speaker"] for t in script.get("speaking_turns") or []
                            if t["start"] < origin + (finish-start)/FPS and origin < t["end"]), "")
            wf1_display.reading_card(P,[start,finish],speaker,"Thought experiment","",pal,
                                     centre=.685,max_height=.14,group="analogy-intro")
    for a,b,body,title,credit in report_cards:
        wf1_display.reading_card(P,[a,b],body,title,credit,pal,centre=.64,max_height=.22,group="field-report")
        P.events.append(a)
    for a,b,role in thought_spans:
        if b <= a:
            continue
        author = thought["excerpt"]["speaker"]
        if role == "definition":
            wf1_display.reading_card(P,[a,b],thought["paraphrase"],author,"",pal,
                                     centre=.636,max_height=.25,group="definition")
        elif role == "citation":
            src = thought["source"]
            credit = " · ".join(filter(None,(thought["edition"],src.get("publisher"),src.get("publication_date"))))
            wf1_display.reading_card(P,[a,b],thought["title"],author,credit+" · "+thought["locator"],
                                     dict(ink="#16232A",accent="#235469"),centre=.43,max_height=.52,group="edition")
        elif role in ("scale","alternative"):
            byline = thought["speaker"] + (" · Thought experiment" if role=="scale" else " · Another example")
            wf1_display.reading_card(P,[a,b],"",byline,"",pal,centre=.602 if role=="scale" else .747,
                                     max_height=.08,group="speaker-example")
        P.events.append(a)
    record_accent = None
    if argument:
        coverage_report["publication_argument"] = argument
        publication = next((r[4]["publication"] for r in ins if
                            (r[4].get("publication") or {}).get("author") == argument["author"]), None)
        compose_notes(P,argument,word_frame,argument_end,pal,(W,H),publication)
    for a, b, page in timed_facts:
        facts = page["facts"]
        if page.get("viewer_line"):
            # Place a short annotation on the synchronous picture. The caption keeps its seat.
            wf1_display.reading_card(P,[a,b],page["viewer_line"],"","",pal,centre=.60)
            fact_pages.append(dict(page, f=[a,b]))
            continue
        if page.get("demo_note"):
            fact = facts[0]
            source = fact["source"]
            credit = " · ".join(filter(None,(source.get("publisher"),source.get("publication_date"))))
            wf1_display.reading_card(P,[a,b],fact["value"],page["demo_note"],credit,pal,
                                     centre=.65,max_height=.34,group="demonstration-note")
            fact_pages.append(dict(page,f=[a,b]))
            continue
        if page.get("publisher_excerpt"):
            wf1_publisher_reading.compose(P,[a,b],page["publisher_excerpt"],pal)
            fact_pages.append(dict(page,f=[a,b]))
            continue
        if page.get("analogy_step"):
            step = page["analogy_step"]
            if not step["label"].strip():
                continue
            heading = ""
            phases_so_far = page.get("comparison_labels") or []
            states = [(label, i == len(phases_so_far)-1) for i,label in enumerate(phases_so_far)] if len(phases_so_far)>1 else []
            wf1_display.reading_card(P,[a,b],"" if states else step["label"],heading,"",pal,
                                     centre=.65,max_height=.24,group="analogy",steps=states)
            fact_pages.append(dict(page,f=[a,b]))
            P.events.append(a)
            continue
        if page.get("principle_plate") or page.get("model_phase"):
            wf1_display.reading_card(P,[a,b],facts[0]["value"],page["heading"],page["credit"],pal,
                                     centre=.635, max_height=.36 if page.get("model_phase") else .26,
                                     group="model-source" if page.get("model_phase") else "principle")
            fact_pages.append(dict(page,f=[a,b]))
            P.events.append(a)
            continue
        if page.get("record_role"):
            role = page["record_role"]
            fact = facts[0]
            stamp = int(fact["time_s"])
            locator = f'{fact["source"].get("publisher") or "Interview"} · {stamp//60}:{stamp%60:02d}'
            # Its classification, byline and locator stay in the record (fact_pages); the screen shows the words.
            heading = credit = ""
            if role in ("wording","return","qualification"):
                body = "“" + fact["value"] + "”"
                if role in ("wording", "qualification"):
                    lo,hi = fact["word_ids"]
                    reading_spans.append((a, min(b,word_frame(hi+1) or b)))
                    omit.extend(clock.words[lo:hi+1])
            else:
                body = record[role+"_label"]
            begin = len(P.items)
            wf1_display.reading_card(P,[a,b],body,heading,credit,pal,centre=.645,max_height=.28,group="record-"+role)
            if role == "return":
                hit = word_frame(record["accent"])
                rows = [it for it in P.items[begin:] if it.get("v") == "quote_body" and it["f"][0] <= hit < it["f"][1]]
                if rows:
                    # Mark the substantial line of the returned record when a
                    # short trailing word wraps to the next line.
                    target = max(rows, key=lambda it: P.R.width(it["v"], it["t"]))
                    record_accent = dict(id="record-return-"+str(a), dev="highlight", f=[hit,target["f"][1]],
                                         t=target["t"],target_id=target["id"],style="under",c=pal["accent"])
            fact_pages.append(dict(page,f=[a,b],body=body,heading=heading,credit=credit,locator=locator,
                                   classification=role,attribution=fact["attribution"]))
            P.events.append(a)
            continue
        if page.get("route_example"):
            fact = facts[0]
            picture = next((pc for pc in P.pictures if a < pc["f"][1] and pc["f"][0] < b
                            and pc.get("source") == fact["source"].get("url")), None)
            credit = (picture or {}).get("document",{}).get("publication") or fact["source"].get("publisher","")
            label = "Example · "+credit
            wf1_display.reading_card(P,[a,b],"" if picture else fact["value"],label,"",pal,
                                     centre=.066 if picture else .468, max_height=.10,group="handoff-example")
            fact_pages.append(dict(page,f=[a,b]))
            continue
        if page.get("sequence_kind") == "handoff":
            from scene.palette.type import handoff_route
            fact = facts[0]
            cues = [(word_frame(step["at"]),step["label"]) for step in page["sequence"]]
            route = handoff_route("handoff-"+str(a), (a,b), cues, width=W, height=H,
                                  voice=P.voices["cap"], ink=pal["ink"], accent=pal["accent"])
            P.items.extend(route["items"])
            P.voices.update(route["voices"])
            wf1_display.reading_card(P,[a,b],"",fact["attribution"]+" · "+fact["value"],"",pal,
                                     centre=.548,max_height=.09,group="handoff-heading")
            P.events.extend(f for f,_ in cues)
            fact_pages.append(dict(page,f=[a,b]))
            continue
        if page.get("scope_cue"):
            fact = facts[0]
            attributed = wf1_display.estimate_credit(fact) if not wf1_display.same_recording(
                fact["source"].get("url"),script.get("source_url")) else fact["attribution"]+" · Analogy"
            wf1_display.reading_card(P,[a,b],fact["value"],attributed,"",pal,
                                     centre=.645,max_height=.29,group="estimate-scope")
            fact_pages.append(dict(page,f=[a,b]))
            P.events.append(a)
            continue
        if page.get("context_cue") or page.get("action_intro"):
            fact = facts[0]
            wf1_display.reading_card(P, [a,b], fact["value"], fact["attribution"], "", pal,
                                     centre=.65, max_height=.25, group="opening-context")
            fact_pages.append(dict(page, f=[a,b]))
            P.events.append(a)
            continue
        if page.get("episode_example") or page.get("gloss"):
            label = "e.g." if page.get("episode_example") else facts[0]["chain"].get("term") or facts[0]["chain"].get("subject") or "Definition"
            wf1_display.reading_card(P, [a,b], facts[0]["value"], label, "", pal,
                                     centre=.67, max_height=.19, group="interview-note")
            fact_pages.append(dict(page, f=[a,b]))
            P.events.append(a)
            continue
        if page.get("estimate_landing") is not None:
            # The speaker's estimate lands in his voice and captions; who estimated it, and whether it was
            # hypothetical, stay in the record. No card held only that byline to the end of the film.
            hypothetical = any(lo <= page["estimate_landing"] <= hi for lo,hi in hypotheticals)
            fact_pages.append(dict(page,f=[a,f_end],credit=facts[0]["attribution"] + (" · Hypothetical" if hypothetical else " · Personal estimate")))
            continue
        if page.get("sequence"):
            fact = facts[0]
            steps = page["sequence"]
            first_cue = word_frame(steps[0]["at"]) if steps[0].get("beat") else a
            if page.get("sequence_kind") == "comparison":
                first_cue = word_frame(steps[0]["at"])
            cue = [first_cue] + [word_frame(step["at"]) for step in steps[1:]] + [b]
            for i,(start,end) in enumerate(zip(cue,cue[1:])):
                if start >= end:
                    continue
                # The episode is never credited on its own speaker's scenario; an outside publisher keeps its credit.
                footer = "" if wf1_display.same_recording(fact["source"].get("url"), script.get("source_url")) else (
                    fact["source"].get("publisher") or "")
                if i == len(steps)-1:
                    footer = page.get("explanation") or footer
                    if page.get("callback_action") and not any(lo < end and start < hi and rec.get("episode_excerpt")
                                                              for lo,hi,_,_,rec in source_rows):
                        footer = page["callback_action"]
                # Who proposed the scenario and how it is classified stay in the record; the steps are on screen.
                heading = ""
                if page.get("sequence_kind") == "comparison":
                    # The final quantity lands in the verbatim cue on its own first word: the final state shows the
                    # states so far, the last one active, never a label alone.
                    final = i == len(steps)-1
                    if page.get("spoken_estimate") or final:
                        wf1_display.reading_card(P,[start,end],"","","",pal,
                            centre=.65,max_height=.23,group="comparison",
                            steps=[(s["label"],j==i) for j,s in enumerate(steps[:i+1])])
                        P.events.append(start)
                        continue
                    wf1_display.reading_card(P, [start,end], steps[i]["label"], "", "", pal,
                                             centre=.65, max_height=.21, group="comparison")
                    P.events.append(start)
                    continue
                if page.get("sequence_kind") == "process":
                    source = steps[i]["source"]
                    credit = source.get("publisher") or source.get("url") or ""
                    wf1_display.reading_card(P, [start,end], steps[i]["label"], credit, "", pal,
                                             centre=.65, max_height=.23, group="process")
                    P.events.append(start)
                    continue
                if page.get("sequence_kind") == "history":
                    source = steps[i]["source"]
                    heading = "Timeline"
                    footer = ("" if source == fact["source"] else source.get("publisher") or source["url"])
                if start in live_beats:
                    wf1_display.reading_card(P, [start,end], "", "", footer, pal, centre=.50 if live_beats[start][1]=="figure" else .67, group="memory-credit")
                    P.events.append(start)
                    continue
                wf1_display.reading_card(P, [start,end], "", heading,
                                         footer, pal, centre=.605,
                                         steps=[(s["label"],j==i) for j,s in enumerate(steps)
                                                if page.get("sequence_kind") not in ("history","process") or j==i])
                P.events.append(start)
            fact_pages.append(dict(page, f=[a,b]))
            continue
        if opinion_byline(facts):
            # The live voice and captions carry this claim. Its attribution stays in the record.
            continue
        if (a, b) in report_spans:
            for i, fact in enumerate(facts):
                claim = fact.get("chain") or {}
                label = wf1_display.CONTEXT_LABELS.get(claim.get("stance")) or wf1_display.ESTIMATE_LABELS.get(claim.get("stance")) or wf1_display.OPINION_LABELS.get(claim.get("stance"))
                speaker = fact.get("attribution") or ""
                source = fact["source"].get("publisher") or fact["source"].get("url") or ""
                body = str(fact["value"])
                statement = wf1_display.source_statement(fact, script.get("source_url"))
                excerpt = fact.get("excerpt")
                if fact.get("record"):
                    record = fact["record"]
                    label = record["heading"]
                    body = statement if record.get("display") == "statement" else "“" + excerpt["words"] + "”"
                    date = record["event_date"]
                    from datetime import datetime
                    for pattern, style in (("%Y-%m-%d", "%d %b %Y"), ("%Y-%m", "%b %Y")):
                        try:
                            date = datetime.strptime(date, pattern).strftime(style)
                            break
                        except ValueError:
                            continue
                    citation = source + " · " + date
                elif fact.get("program_entry"):
                    entry = fact["program_entry"]
                    body, label = entry["title"], source
                    citation = "Talk by " + entry["speaker"] + " · " + entry["date"]
                elif fact.get("example"):
                    body = statement
                    label = fact.get("credit") or source + " · Example"
                    citation = ""
                elif excerpt:
                    body = "“" + excerpt["words"] + "”"
                    label = excerpt["speaker"]
                    date = fact["source"].get("publication_date")
                    if date:
                        from datetime import datetime
                        try:
                            date = datetime.strptime(date, "%Y-%m").strftime("%B %Y")
                        except (TypeError, ValueError):
                            pass
                    # The exact section stays in the source report. Keep a recording's time on screen.
                    location = excerpt["locator"] if claim and (not date or claim.get("event")==excerpt["event"]) else None
                    citation = " · ".join(dict.fromkeys(filter(None, (excerpt["event"], date, location))))
                    if (a,b) in live_citations and fact.get("perspective", {}).get("stance") == "concern":
                        from urllib.parse import urlsplit
                        label = source + " · " + excerpt["event"]
                        citation = urlsplit(excerpt["url"]).hostname or excerpt["locator"]
                elif statement:
                    body = statement
                    value = str(fact["value"])
                    date = fact.get("publication_date") or fact["source"].get("publication_date")
                    # Older cards carry a dated value. Keep it apart from the prose.
                    stamp = date or (value if not fact.get("statement") and value not in statement else "")
                    citation = " · ".join(dict.fromkeys(filter(None, (speaker, fact["source"].get("author"), source, stamp))))
                    speaker = ""
                    if fact.get("perspective"):
                        label = source
                        others = [s.get("publisher") or s["url"] for s in fact.get("supporting_sources", [])
                                  if s.get("url") != fact["source"].get("url")]
                        citation = " · ".join(dict.fromkeys(filter(None, (fact["source"].get("author"), date, *others))))
                elif claim:
                    citation = " · ".join(filter(None, (speaker if label else None, source, fact.get("relation"))))
                else:
                    body = " ".join(filter(None, (fact.get("qualifier"), body, fact.get("relation"))))
                    citation = source
                span = [a + round((b - a) * k / len(facts)) for k in (i, i + 1)]
                if fact.get("visible_statement") and fact.get("figure_url"):
                    for during,text in wf1_display.figure_readings(span, fact, P.pictures):
                        wf1_display.reading_card(P, during, text, label or speaker, citation, pal)
                elif (a,b) in live_citations:
                    wf1_display.reading_card(P, span, body, label or source, citation, pal, centre=.64)
                elif (a,b) in source_pages:
                    perspective = fact.get("perspective")
                    if perspective:
                        wf1_display.reading_card(P, span, "", perspective["speaker"]+" · Recollection"
                            if perspective["stance"] == "recollection" else perspective["speaker"]+" · Interview",
                            "", pal, centre=.735, max_height=.08, group="interview-credit")
                    wf1_display.reading_card(P, span, body, label or speaker, citation, pal,
                                             centre=.44, max_height=.55)
                else:
                    wf1_display.reading_card(P, span, body, label or speaker, citation, pal)
            supplemental = all((f.get("chain") or {}).get("stance") == "definition" for f in facts)
            if not supplemental and (a,b) not in source_pages and not all(wf1_display.source_statement(f, script.get("source_url")) for f in facts):
                reading_spans.append((a, b))
                omit.extend(clock.words[page["first"]:page["last"] + 1])
            fact_pages.append(dict(page, f=[a, b]))
            P.events.append(a)
            continue
        rows = wf1_display.typeset(page["facts"], P.R, DISPLAY_W * W, cased)
        y = cap_y - .075
        seats = []
        for k in reversed(range(len(rows))):
            line, px, emphasis = rows[k]
            vk = f"dsp_fact{a}_{k}"
            P.voices[vk] = dict(P.voices["dsp"], px=px)
            seats.append((line, vk, y, emphasis))
            y -= (P.R.cap(vk) + 18) / H
        # The final seat can be on the dark page beside a bright paper. Measure contrast there at draw time.
        for line, vk, base, emphasis in reversed(seats):
            ink = pal["accent"] if emphasis else pal["ink"]
            land(a, b, line, vk, base, ink, stroke=DARK_INK, contrast_shadow=True, fact_type=True, text_group=f"fact{a}")
        fact_pages.append(dict(page, f=[a, b]))
        P.events.append(a)

    proposed = d.get("display") or []
    for row in proposed:
        if len(shown) >= DISPLAY_MOST:
            break
        try:
            seg, text = int(row["seg"]), " ".join(str(row["text"]).split())
        except (KeyError, TypeError, ValueError):
            continue
        if not (0 <= seg < nseg) or not text or any(text.lower() in t.lower() or t.lower() in text.lower() for _, _, t in shown):
            continue
        hit = F.said_at(clock, seg, text)
        if hit is None:
            continue
        a = max(Clock.f(hit[0]) - 1, 1)
        if a < 2*FPS or any(abs(a - x) < 2.0 * FPS for x, _, _ in shown) or a >= f_voice_end - 12:
            continue
        b = int(min(a + 1.15 * FPS, f_end, Clock.f(clock.segs[seg][1]) + 10))
        # A display word cannot label the next documentary subject. If the
        # interval is too short for display, ordinary wordwise captions carry it.
        next_subject = [round(w['t0']*FPS)+LEAD_F for w in coverage['windows'] if round(w['t0']*FPS)+LEAD_F>a+1]
        if next_subject:
            b = min(b,min(next_subject))
        if demo_span and a < demo_span[1] and demo_span[0] < b:
            continue
        if b - a < 14 or on_evidence(a,b):
            continue
        if record_span and a < record_span[1] and record_span[0] < b:
            continue
        if thought and a < (word_frame(thought["last"]+1) or f_end) and word_frame(thought["first"]) < b:
            continue
        if any(a < page["f"][1] and page["f"][0] < b for page in fact_pages):
            continue
        role = row.get("role") or "hook"
        if role == "name" and not row.get("perform"):
            # Captions retain the spoken name. The identifying super belongs to its picture.
            continue
        import palette_menu
        # A Director can name the same phrase in both its display list and its timed type ask.
        # Let that performance carry the display. The palette hands off the ordinary captions
        # on the frames where the performed words actually appear, including after a fallback.
        performed = next((ask for ask in pre if ask["dev"] in palette_menu.REPLACES
                          and ask["dev"] not in palette_menu.FIGURES and isinstance(ask.get("f"), list)
                          and ask["f"][:1] == [a]
                          and all(palette_menu.drawn(dict(dev=ask["dev"], args=ask), text))), None)
        # A relit phrase can span several display rows and start a frame
        # before the display. Its timed lettering owns the whole phrase.
        lamp = any(ask["dev"] == "lamp" and ask["at"][0] < b and a < ask["at"][1]
                   and [F.norm_word(w) for w in str(ask.get("t") or "").split()] ==
                       [F.norm_word(w) for w in text.split()] for ask in pre)
        if lamp or performed:
            shown.append((a, b, text))
            P.events.append(a)
            continue
        perf = row.get("perform") if isinstance(row.get("perform"), dict) else None
        if perf and perf.get("dev"):
            # the model chose the device that makes this row's type perform (palette_menu): the palette draws it on the
            # scene's word clock, ending by the row's window (b) or its sentence, never past the next subject
            limit = min([Clock.f(clock.segs[seg][1]) + 10] + next_subject)
            ask = palette_menu.ask_for(row, seg, text, a, b, len(devices), limit=limit)
            devices.append(ask)
            if perf["dev"] in palette_menu.REPLACES:
                # a device that draws the words itself takes the row's place and the caption words it draws; a word of
                # the row it does not draw stays in the caption, which then keeps its seat (the device seats itself off it)
                mask = palette_menu.drawn(ask, text)
                span = F.said_span(clock, seg, text)
                if all(mask):
                    device_omit += span
                else:
                    device_omit += palette_menu.omit_of(span, text, mask, F.norm_word)
                P.events.append(a)
                shown.append((a, b, text))
                continue
        spoken_a = a
        # If a stencil already performs this same word, show the display
        # phrase on its release. Its words and the original caption survive.
        tokens = {F.norm_word(w) for w in text.split()}
        for ask in pre:
            span = ask.get("f")
            if ask.get("dev") != "diecut" or not isinstance(span, list) or F.norm_word(str(ask.get("t", ""))) not in tokens:
                continue
            if a < span[1] and span[0] < b and f_end - span[1] >= 10:
                length = b - a
                a, b = span[1], min(f_end, span[1] + length)
        rows = display_rows(P.R, P.voices["dsp"], cased(text), cased(str(row.get("key") or "")), role)
        base_y = cap_y - 0.062                           # the lowest baseline of the block, clear above the caption seat
        ys = [base_y]
        for k in range(len(rows) - 2, -1, -1):           # upward: the line below's cap height and a gap
            ys.insert(0, ys[0] - (0.74 * rows[k + 1][1] + 0.16 * min(rows[k][1], rows[k + 1][1])) / H)
        top = ys[0] - 0.74 * rows[0][1] / H
        prefer = pal["accent"] if any(ch.isdigit() for ch in text) or row.get("accent") else pal["ink"]
        ground = ground_at(a + 4, max(top, 0.0), base_y + 0.01)
        ink, edge = contrast_ink(ground, prefer, [pal["ink"], pal["accent"]])
        big = max(range(len(rows)), key=lambda k: rows[k][1])
        for k, (line, px) in enumerate(rows):
            P.voices[f"dsp{a}_{k}"] = dict(P.voices["dsp"], px=float(px))
        for k, (line, px) in enumerate(rows):
            vk = f"dsp{a}_{k}"
            line_ink, line_edge = (DARK_INK, pal["accent"]) if role == "contrast" and k == big else (ink, edge)
            plate = {"backplate": pal["accent"]} if role == "contrast" and k == big else {}
            land(a, b, line, vk, ys[k], line_ink, **plate, delay=0 if k == big else min(2, b - a - 1), stroke=line_edge, on=a)
        if a == spoken_a:
            omit += F.said_span(clock, seg, text)
        P.events.append(a)
        shown.append((a, b, text))
    # The bare stretches the film check named, filled with a designed type moment of what is said there
    # (wf1_hold_fill): the film's dark ground over the take, the words in its display face, the key line in its accent.
    hold_cards = []
    for card in hold_fill.get("cards") or []:
        a, b = max(int(card["f"][0]), 1), min(int(card["f"][1]), f_end - 1)
        if b - a < 12:
            continue
        # a display row on the same frames keeps its words (its caption words were handed to it): the card moves to
        # the stretch's frames clear of it when there are enough, else the layout pass seats both
        # busy: the display rows and every type device that draws words over these frames (a performed row runs to its
        # bound, a Director's word device over its own span; 19 Dec, Raj 13: a card sat on "ANY OF THAT")
        import palette_menu
        typed = [(x, y) for x, y, _ in shown]
        typed += [(int(q["at"]["f"]), int(q.get("bound") or q["at"]["f"])) for q in devices
                  if isinstance(q.get("at"), dict) and isinstance(q["at"].get("f"), int)]
        typed += [(int(q["f"][0]), int(q["f"][1])) for q in pre
                  if q.get("dev") in palette_menu.REPLACES and isinstance(q.get("f"), list) and len(q["f"]) == 2]
        busy = sorted((x, y) for x, y in typed if x < b and a < y)
        if busy:
            free = [(lo, hi) for lo, hi in ((a, busy[0][0]), (busy[-1][1], b)) if hi - lo >= 24]
            if free:
                a, b = max(free, key=lambda r: r[1] - r[0])
        lines = [cased(t) for t in card["lines"]]
        key = min(int(card.get("key") or 0), len(lines) - 1)
        P.block([a, b], [0.0, 0.0, 1.0, 1.0], HOLD_CARD_GROUND, z=6, hold_card=True)
        rows = []
        for k, t in enumerate(lines):
            cap = float(P.voices["dsp"]["px"]) * (1.0 if k == key else 0.52)
            P.R.voices["_fit"] = dict(P.voices["dsp"])
            try:
                px = max(CAP_PX * 1.05, min(cap, P.R.fit_px("_fit", t, DISPLAY_W * W, cap)))
            finally:
                P.R.voices.pop("_fit", None)
            rows.append((t, px))
        heights = [0.74 * px / H for _, px in rows]
        gap = 0.022
        total = sum(heights) + gap * (len(rows) - 1)
        y = HOLD_CARD_Y - total / 2
        for k, (t, px) in enumerate(rows):
            y += heights[k]
            vk = f"hold{a}_{k}"
            P.voices[vk] = dict(P.voices["dsp"], px=float(px))
            # one text group: the layout moves the card's lines together, in their reading order (19 Dec, Raj 09:
            # one line was seated apart, below the caption)
            land(a, b, t, vk, r4(y), pal["accent"] if k == key else pal["ink"], delay=0 if k == key else min(2, b - a - 1),
                 stroke="#0B0A09", on=a, hold_card=True, text_group=f"hold-card-{a}")
            y += gap
        P.events.append(a)
        shown.append((a, b, " ".join(card["lines"])))
        hold_cards.append(dict(f=[a, b], lines=card["lines"], kind=card.get("kind")))
    shown.sort()
    for a, b, text, pic in labels:
        if demo_span and a < demo_span[1] and demo_span[0] < b:
            continue
        if b - a < 14 or on_evidence(a,b):
            continue
        if pic in document_pics:
            # The full byline remains in the picture credit. Wrap it at its reading size.
            wf1_display.reading_card(P, [a,b], "", "", text, pal, centre=.09, group="figure-credit")
            continue
        t = text.upper()
        rows = [t]
        words = t.split()
        if P.R.width("lab", t) / W > 0.66 and len(words) > 1:          # a long name goes on two lines, never smaller
            n = min(range(1, len(words)), key=lambda n: max(P.R.width("lab", " ".join(words[:n])), P.R.width("lab", " ".join(words[n:]))))
            rows = [" ".join(words[:n]), " ".join(words[n:])]
        wd = max(P.R.width("lab", r_) for r_ in rows) / W
        if wd > 0.66:
            continue
        y = 0.752
        for n, r_ in enumerate(rows):
            P.word([a, b], r_, "lab", 0.5, y + 0.036 * n, pal["ink"], 0.95, align="c", z=7, role="stat", name_picture=pic,
                   text_group=f"picture-credit-{pic}-{a}")
    cue_starts = {step["at"] for _,_,page in timed_facts if page.get("sequence_kind") == "comparison"
                  for step in page["sequence"]}
    cue_starts.update(r['first'] for r in reading.get('voice_entries', []))
    # A comparison's consequence is withheld until it is heard, the closing one too: the closing phrase still
    # becomes one caption held to the end once its last word lands (closing_phrase below), never printed early.
    reveal_words = {p["first"] for _,_,p in timed_facts if (p.get("analogy_step") or {}).get("reveal")}
    reveal_words.update(c["reveal"] for _,_,c in research_views)
    for _,end,dial in instrument_scenes:
        # As the speaker acts out the change and its consequence, ink each word
        # when heard. The next line can no longer print the end of a joke early.
        reveal_words.update(i for i in range(dial["at"]["w"], len(clock.words)) if word_frame(i) < end)
    marks = acted.restarts(d.get("caption_restarts", reading.get("caption_restarts")), len(clock.words))
    caption_clock, gaps = (acted.caption_clock(clock,marks,take["path"],sup["ffmpeg"],LEAD_F/FPS)
                           if marks else (clock,[]))
    ends = set(d.get("caption_ends") or ())
    groups = [(step["at"],step["last"]) for _,_,page in timed_facts if page.get("spoken_estimate")
              for step in page["sequence"]]
    if (marks or groups or hypotheticals) and not ends:
        phrase_tails = {id(ws[-1]) for _,_,_,ws in clock.phrases()}
        ends.update(i for i,w in enumerate(clock.words) if id(w) in phrase_tails)
    for first,last in [*groups,*hypotheticals]:
        cue_starts.add(first)
        if last+1 < len(clock.words):
            cue_starts.add(last+1)
        ends.difference_update(range(first,last))
        ends.add(last)
    for mark in marks:
        ends.difference_update(range(mark["question"], mark["end"]))
        cue_starts.update((mark["fragment"], mark["question"]))
        ends.update((mark["fragment"], mark["end"]))
    if contrast:
        cue_starts.add(contrast["pivot"])
        reveal_words.add(contrast["switch"])
    if marks and (omit or device_omit):
        def on_caption_clock(ws):
            original_ids = {id(w) for w in ws}
            return [caption_clock.words[i] for i,w in enumerate(clock.words) if id(w) in original_ids]
        omit, device_omit = on_caption_clock(omit), on_caption_clock(device_omit)
    # A word yields its caption only to copy laid out at its time. The words a palette device draws are not laid out
    # yet (scene.palette at the render), so they leave the caption on the device's own hand-off, never on this check.
    caption_holds, omit = wf1_display.caption_handoffs(
        P.items, caption_clock.words, reading_spans, omit, Clock.f)
    kept = {id(w) for w in omit}
    omit += [w for w in device_omit if id(w) not in kept]
    lines = F.caption_build(P, caption_clock, "cap", cap_y, f_end=min(f_voice_end + 8, f_end), z=5,
                            hold=caption_holds, omit=omit, phrase_ends=sorted(ends),
                            accents=d.get("caption_accents") or (), accent_ink=None, cue_starts=cue_starts, reveal_words=reveal_words)
    # one caption style a film: the film's caption ink on every page (the display words carry the accent), never a page
    # in the accent colour (17 Dec rating: film 13's yellow pages, film 14's cyan ones)
    for i,off in gaps:
        onset = Clock.f(caption_clock.words[i]["t0"])-1
        for cap in P.items:
            if cap.get("role") == "cap" and cap["f"][0] <= onset+1 < cap["f"][1]:
                cap["f"][1] = max(cap["f"][0]+1,min(cap["f"][1],Clock.f(off)))
    closing_phrase = any(p["last"] == len(clock.words)-1 and (p.get("analogy_step") or {}).get("reveal")
                         and not p["analogy_step"].get("label") for _,_,p in timed_facts)
    applied_close = any(p.get("case_phase") == "application" and p["last"] == len(clock.words)-1
                        for _,_,p in timed_facts)
    if closing_phrase or applied_close or closing:
        captions = [it for it in P.items if it.get("role") == "cap"]
        if captions:
            last_caption = max(captions,key=lambda it:it["f"][1])
            if last_caption["f"][1] >= f_voice_end-1:
                # every word of the closing page is held together, never its last item alone (17 Dec rating, film 13:
                # "we're" stayed on the seat while the rest of the payoff line was seated over his brows)
                page = [it for it in captions if it["f"][1] == last_caption["f"][1]
                        or (isinstance(it.get("page"), int) and it.get("page") == last_caption.get("page"))]
                for it in page:
                    if applied_close or closing:
                        # The subtitle owns the complete sentence and its reading breath.
                        # End it on the first card-join frame after the source word releases.
                        it["f"][1] = max(it["f"][1], caption_handoff)
                    else:
                        it["f"][1] = max(it["f"][1], f_end)
    take_keys = {pc["key"] for pc in pieces}
    live_shots = [it["f"] for it in P.items if it.get("k") == "shot" and it.get("pic") in take_keys]
    for word in list(P.items):
        if word.get("role") == "cap":
            # On the scale comparison its spoken cue is the graphic. Enlarge that
            # single line in the reserved reading area without setting it twice.
            closing_quantity = any(word["f"][0] == word_frame(first) for first,_ in hypotheticals)
            if closing_quantity or any(role in ("scale","landing") and a <= (sum(word["f"])/2) < b for a,b,role in thought_spans):
                line = word["t"]
                size = P.R.fit_px("cap",line,(2*F.RAIL_X-1)*W,86)
                voice = "scale-cue-" + str(size)
                P.voices[voice] = dict(P.voices["cap"],px=size,track=0)
                word.update(v=voice,x=.5-P.R.width(voice,line)/(2*W))
            if word.get("ink") == pal["accent"] and any(
                    a < word["f"][1] and word["f"][0] < b for a,b in live_shots):
                ground = ground_at(word["f"][0], cap_y-.06, cap_y+.02)
                if plate := caption_plate(ground, word["ink"]):
                    word["backplate"] = plate
            word["chunk"] = f'caption-p{word["page"]}' if isinstance(word.get("page"), int) else f'caption-{word["f"][1]}'
            for cue,(end,role,index) in live_beats.items():
                a,b = word["f"]
                if role == "figure" and a <= cue < b <= end and d.get("caption_ends"):
                    wf1_display.figure_cue(P, word, clock, index, cue, pal)
                    break
    P.items = inside(P.items, f_end)
    P.items = ink_by_ground(P.items, P.voices, bright)
    film = dict(grain=float(st["grain"]), vignette=float(st["vignette"]), over_type=False, grade=dict(lift=0, gamma=1, gain=1, sat=1, contrast=1, temp=0, tint=0))
    l1 = P.done(sup.get("sid", "wf1"), f_end, int(d.get("seed", 1114)), film)
    # The pace of each section is its energy (the Director's): a strobe section's pictures and framings are cut down to
    # two frames, a hold section's held up to about four seconds; brisk sections take the film's own band below.
    bands = []
    if secs:
        DR = _director()
        pace_, _, _ = F._engines()
        groups = {}
        take_keys = {pc["key"] for pc in pieces}
        for it in l1["items"]:
            if it["k"] == "shot" and it["id"] in drive_ids:
                en = (section_at(it["f"][0]) or {}).get("energy") or "brisk"
                if en in ("strobe", "hold"):
                    groups.setdefault((en, it.get("pic") in take_keys), set()).add(it["id"])
                    if any(a_ <= it["f"][0] < b_ for a_, b_ in mono_spans):
                        it["look"] = "mono_silver"           # the section's black and white, before its framings are cut
        for en, is_take in sorted(groups):
            ids = groups[(en, is_take)]
            try:
                l1 = pace_.drive_l1(l1, sup.get("work") or "/", stress, meta=meta, family=d.get("family") or "podcast",
                                    only=ids, band=DR.energy_band(en, d["band"], take=is_take))
                bands.append(dict(energy=en, take=is_take, shots=len(ids),
                                  **{k: v for k, v in (l1.get("pace") or {}).items() if k in ("hold_median", "hold_max", "eased", "punches", "whips")}))
                drive_ids -= ids
            except Exception as e:  # noqa: BLE001 - a section the driver cannot cut keeps the film's own band
                bands.append(dict(energy=en, take=is_take, fault=repr(e)[:200]))
    # the film's word clock, for the palette's devices: each word on the frame a display word lands on it, and its sentence
    l1["said"] = said
    # the Director's story beats for the sound's hero hits (worker/score/sound_screen.py): a beat it held (energy hold)
    # lands a short dry hit, not a trailer impact (lane sfx-moments, 20 Nov: an impact on a suicide line read wrong)
    l1["sound_beats"] = [dict(f=int(word_frame(b["w"])), role=b.get("role"), energy=b.get("energy"))
                         for b in (dr.get("beats") or []) if isinstance(b, dict) and isinstance(b.get("w"), int)
                         and b.get("role") in ("hook", "turn", "payoff", "close") and word_frame(b["w"]) is not None]
    # the story's moments for the sound (worker/score/sound.py _story_moment_cues): the Director's hook, turn, number and
    # payoff beats, and the film's own hook, turn and payoff where it has no Director; each is heard on the real change
    # on screen nearest it (17 Dec rating: one sound across 32-40 cuts)
    moments = [dict(f=int(word_frame(b["w"])), role=b.get("role")) for b in (dr.get("beats") or [])
               if isinstance(b, dict) and isinstance(b.get("w"), int) and word_frame(b["w"]) is not None
               and b.get("role") in ("hook", "turn", "payoff", "figure", "close")]
    roles = {m["role"] for m in moments}
    for role, f in (("hook", LEAD_F + 1), ("turn", story_turn_f), ("payoff", turn_f)):
        if role not in roles and f is not None:
            moments.append(dict(f=int(f), role=role))
    l1["story_moments"] = sorted(moments, key=lambda m: m["f"])
    l1["workflow_text_layout"] = True
    l1["picture_bound_sound"] = True
    l1["story_cues"] = (d["retained_story_cues"] if "retained_story_cues" in d
                        else _director().sound_cues(dr, word_frame, picture_keys={pid: keys.get(path, path) for pid,path in (dr.get("pictures") or {}).items()}))
    if devices:
        l1["devices"] = devices
    l1 = F.engines_finish(l1, sup, stress, drive_ids, meta, dict(d, look_pictures=look_pics),
                          turn_f=story_turn_f if story_turn_f is not None else turn_f, mono=mono_spans,
                          clear=[0.10, cap_y - 0.085, 0.90, cap_y + 0.02],
                          spoken=[(w["t0"] - LEAD_F / FPS, w["t1"] - LEAD_F / FPS) for w in clock.words])

    from wf1_layout import seat_display, caption_restarts, caption_pages
    # Use the final camera crops, not the source face coordinates.
    for path, key in keys.items():
        if key not in meta:
            rec = next((r for rows in list(pics.values()) + list(footage.values()) for r in rows if r["path"] == path), {})
            meta[key] = dict(faces=F.face_meta(rec))
    l1["speaker_layout"] = {pc["key"]: meta[pc["key"]] for pc in pieces if meta[pc["key"]]["faces"]}
    # A name super on the interview follows both the audible turn and the visible
    # camera asset. The palette resolves actual picture spans after its other cuts.
    # Its name is the face's (wf1_identity): a turn the script labelled from the words alone is corrected from the
    # face that talks, and a turn whose voice is off camera has its super moved to where its owner talks.
    turns = script.get("speaking_turns") or d.get("claims") or []
    credits, super_rows = wf1_identity.place_supers(turns, pieces, identity, fps=FPS, lead=LEAD_F,
                                                    source_start=script.get("source_start", 0), url=script.get("source_url"))
    l1["interview_credits"] = credits
    coverage_report["speaker_identity"] = dict(
        people={k: {f: v for f, v in r.items() if f in ("name", "how", "why", "talk_s", "seen_s", "similarity")}
                for k, r in (identity.get("people") or {}).items()},
        cast=identity.get("cast"), fault=identity.get("fault") or identity.get("why"), supers=super_rows, talker=talker_rows)
    title_layout = seat_display(l1, meta, P.R)
    caps = [i for i in l1["items"] if i["k"] == "word" and i.get("role") == "cap"]
    if caps:
        # The final renderer measures contrast beneath the actual positioned glyphs.
        first_word = caption_pages(caps)[0][2][0]
        cap_y = float(first_word["y"][-1] if isinstance(first_word["y"], list) else first_word["y"])
    restarts = caption_restarts(l1)
    if restarts:
        raise RuntimeError(f"caption track restarts in chunks: {restarts}")

    def frame_of(seg, word):
        if not (0 <= seg < nseg):
            return None
        hit = F.said_at(clock, seg, word)
        return Clock.f(hit[0]) - 1 if hit else None
    # The Director's asks, in programme frames, for the palette to lay at the render (chain.lay_devices): every device
    # the engine can draw, the alien bank's included, each landing or falling back to its next device
    notes, asks = [], []
    if dr:
        DR = _director()
        # a picture the film placed is its scene asset; one it did not is its path, which the palette reads from the pool
        by_id = {pid: keys.get(path) or path for pid, path in (dr.get("pictures") or {}).items()}
        asks, notes = DR.palette_asks(dr, word_frame, seg_span, by_id.get, f_end)
        # a memory finish (gate, projector, tape, bloom...) is laid only over the pictures that show the past the story
        # tells; the present (the take, today's pictures) keeps its colour (wf1_past)
        asks, past_notes = wf1_past.past_finishes(asks, [tuple(p["f"]) for p in P.pictures if p.get("finish") == "black and white"])
        notes = list(notes) + past_notes
        owned = list(model_spans) + ([demo_span] if demo_span else [])
        if thought:
            owned.append((word_frame(thought["first"]), word_frame(thought["last"]+1) or f_end))
        if owned:
            from scene.palette import span as device_span
            def independent(ask):
                start,end = device_span(ask, l1)
                return all(end <= lo or hi <= start for lo,hi in owned)
            asks = [ask for ask in asks if independent(ask)]
        if asks:
            l1["devices"] = list(l1.get("devices") or []) + asks        # after the rows whose type performs (perform)
    if thought:
        index = thought["accent"]
        hit = word_frame(index)
        ink = "#235469" if any(lo <= hit < hi for lo,hi in bright) else pal["accent"]
        accent = dict(id="spoken-scale", dev="highlight", f=hit, t=clock.words[index]["w"],
                      target_role="cap", style="under", c=ink)
        asks.append(accent)
        l1.setdefault("devices", []).append(accent)
    if record_accent:
        asks.append(record_accent)
        l1.setdefault("devices", []).append(record_accent)
    why = notes
    changes = sorted({it["f"][0] for it in l1["items"] if it["k"] == "shot"})
    for s_ in l1.get("sound") or []:
        P.events.append(int(s_["event_f"]))
    cover = sum(x[1] - x[0] for x in ins) / max(f_voice_end, 1)
    look_f = sorted({0, 12, 40, *[x[0] + 5 for x in ins], *[x[1] + 8 for x in ins[::2]], *[a + 10 for a, _, _ in shown],
                     *([turn_f + 10] if turn_f is not None else []), f_end - 3})
    dev_events = _director().device_events(asks) if asks else []
    beats = dict(dur_f=f_end, voice_f=[LEAD_F, f_voice_end], cuts=sorted(set(cut_pts)), changes=changes,
                 events=sorted(set(P.events) | set(cut_pts) | set(changes) | {it["f"][0] for it in l1["items"] if it["k"] == "card"}
                               | {e["f"] for e in dev_events if 0 <= e["f"] < f_end}),
                 device_events=dev_events,
                 pictures=P.pictures, on_screen=P.shown, caption_y=cap_y, caption_lines=lines, caption_contract=CAPTION_CONTRACT, display=[dict(f=[a, b], text=t) for a, b, t in shown],
                 display_facts=fact_pages, interview_accounts=personal_accounts, research_facts=research_pages, publisher_reading=reading_plan, field_report=report, thought_experiment=thought,
                 display_count=dict(proposed=len(proposed), landed=len(shown)),
                 labels=[dict(f=[a, b], text=t, pic=pic) for a, b, t, pic in labels], turn_f=turn_f, story_turn_f=story_turn_f, pace=l1.get("pace"), cutaway_share=round(cover, 3),
                 style=style_id, layout=(sorted(set(layouts_used)) if dr and len(set(layouts_used)) > 1 else (layouts_used[0] if dr and layouts_used else st["layout"])), placement_check=placement_report, coverage=coverage_report,
                 title_layout=title_layout, caption_restarts=restarts, face_metadata=meta,
                 finishes=dict(black_and_white=len([p for p in P.pictures if p.get("finish")]), flashes=len(flashes), dark_ink_spans=len(bright),
                               take_past=[list(sp) for sp in take_past], past_share=round(past_share, 3),
                               past_pictures=past_pics,
                               past_look_share=round(len({f for p in P.pictures if p.get("finish") == "black and white"
                                                          for f in range(int(p["f"][0]), int(p["f"][1]))}
                                                         | {f for a in asks if wf1_past.memory_surface(a) and isinstance(a.get("f"), list)
                                                            for f in range(int(a["f"][0]), int(a["f"][1]))}) / max(f_end, 1), 3),
                               balanced=sum(1 for it in l1["items"] if it.get("k") == "shot" and it.get("grade") and it.get("pic") not in {pc["key"] for pc in pieces})),
                 devices=dict(by=dr.get("by"), asked=[a["dev"] for a in asks], notes=why, layouts=sorted(set(layouts_used)),
                              sections=[dict(f=[a_, b_], words=[s_.get("start"), s_.get("end")], surface=s_.get("surface"),
                                             layout=s_.get("layout"), energy=s_.get("energy")) for a_, b_, s_ in secs], bands=bands),
                 alien=dict(asked=[a["dev"] for a in asks if a["dev"] in ("rhyme", "diecut", "lamp", "arc", "answer")]),
                 perform=[dict(dev=x["dev"], beat=x.get("beat"), at=x.get("at")) for x in devices],
                 sound_design=dict(l1.get("sound_design") or {}),       # with its dropped list: a refusal is measured, never guessed
                 hold_fill=dict(level=hold_fill.get("level"), cards=hold_cards,
                                breaks=[pc["f"] for pc in pieces if pc.get("hold_break")]) if hold_fill else None,
                 look=[f for f in look_f if 0 <= f < f_end])
    return l1, beats
