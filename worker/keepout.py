"""Face and safe-area keep-out for motion graphics and the captions near them.

Showcase judging (Oct 2026): the '140' counter sat across Peter Thiel's mouth
for the whole payoff (and the push-in drew his face further into it), the
'Elon Musk' lower third ran across his mouth and chin, and slams reached
92-97% of the frame width, into Instagram's right button rail. The human
references never cover a face. Placement was a fixed y the agent typed from
memory; nothing compared the drawing with where the face actually is.

What is compared, at write time (add_motion_graphic / set_motion_graphic):

- The graphic: the write-time probe's INK box (motion_engine.INK_ALPHA —
  type, strokes and plates, not soft scrims or blooms), settled (an entrance
  overshoot in the first ENTRANCE_S is left out when later samples exist).
- The face: boxes measured on the SOURCE frames under the item's window (a
  high-recall cascade pass on exact frames when the tool can decode them,
  else the index's spatial samples), then mapped into OUTPUT coordinates at
  every TRACK_STEP_S of the window through what the render does to the
  picture: the frame crop and focus track (renderer.picture_mapping), the
  shared camera's zoom at that program second (renderer.zoom_state_at) and an
  active picture card. A push-in that grows the face into a graphic is seen.
- The 9:16 platform safe area: >= 6% side margins, the right ~12% clear
  between y 0.5 and 0.85 (the button rail), nothing below y 0.80.

When the graphic covers a face (or leaves the safe area) the solver moves it
to the nearest clear zone with the template's own knobs — ``y``; ``x``,
``align`` or ``side`` where it has them; a size/width step (at most 25%) when
that is cheaper than a long move or the only way to fit the safe width —
predicting each candidate's box, then rendering the cheapest few in one
browser session and keeping the first whose REAL ink is clear (a second
round searches over what the first measured). The tool says what moved; when
nothing fits the graphic stays and the tool returns a NOTE.
``allow_face_overlap`` keeps a deliberate design; ``behind_subject`` graphics
are behind the speaker by construction.

A lane with no browser (the agent, MCP and shorts lanes ship no Chromium, so
this is what production writes run) compares the template's NOMINAL ink
instead and says the box was estimated: the example's probed box moved by
the item's y/x/size, the lower third sized by its own copy and side. A move
there must clear the face by a full CLEARANCE (the estimate can be a wrapped
line short), and only templates whose width is their own knob
(COLUMN_TEMPLATES) are also moved out of the margins and the button rail.

Captions: the item stores ONE measurement, ``footprint`` (the box captions
keep clear of — the probe's COVER box, motion_engine.COVER_ALPHA, at the
final placement, or the estimated box on a browserless lane, flagged
``estimated`` — the frame aspect it was measured at and the face zones of
the window). The caption plan (worker/caption_carry.py, the one placement
pass for the libass and the motion captions alike) moves the captions a
graphic does not show into the nearest band clear of that box AND those
face zones (and the hair above them when there is room), so moving the
graphic never pushes a caption onto the mouth. The solver itself only
prices a spot on the caption band (CAPTION_PENALTY for ink on a caption
block, CAPTION_NEAR_PENALTY where only the stored box, as the plan sees it,
touches one, and CAPTION_NO_ROOM_PENALTY on top where the plan would find
no band clear of it and the face, so the captions would stay on it or go
mute — caption_room): word-level muting keeps captions running beside most
graphics.
"""

import json
import math
import os
import threading

import caption_carry

# ── the 9:16 platform safe area (output-frame fractions) ──────────────────
SAFE_X0, SAFE_X1 = 0.06, 0.94
SAFE_Y0, SAFE_Y1 = 0.06, 0.80
RAIL_X1, RAIL_Y0, RAIL_Y1 = 0.88, 0.50, 0.85
PORTRAIT_MIN = 1.6          # H/W at which the vertical-feed safe area applies
EDGE_TOL = 0.006            # measurement slack on a safe-area edge

# ── the face ──────────────────────────────────────────────────────────────
# A detected face box spans roughly brow/hairline to chin; the zone adds the
# forehead and chin a box can clip. The mouth band is its lower middle.
FACE_PAD = (0.06, 0.15, 0.06, 0.03)       # left, top, right, bottom x box size
MOUTH = (0.22, 0.58, 0.22, 0.08)          # insets: left, top, right, bottom
CHIN = (0.2, 0.14, 0.2, 0.03)             # inset left/right; reach above and
                                          # below the box bottom (x box size)
CHIN_HIT = 0.25             # share of the chin band a graphic may not cover
# A cascade box's lower edge lands anywhere from the lower lip to the neck,
# so a graphic must cover a real share of the zone (about the lower 15% of
# the face across its width) or of the mouth band before it counts as on the
# face: type tucked under the chin is the chest band, not a collision.
FACE_HIT = 0.10             # share of the face zone a graphic may not cover
# ...nor may a graphic lie mostly INSIDE a face zone: on a face that fills the
# frame (a tight close-up) a small graphic covers under FACE_HIT of the huge
# zone while sitting on the cheek (round 7 integration: once a counter could
# shrink to size 0.4, the solver offered spots inside a frame-filling face)
BOX_ON_FACE = 0.5           # share of the graphic's own box
MOUTH_HIT = 0.10            # share of the mouth band
HIT_SHARE = 0.15            # share of the faced moments that must collide
CLEARANCE = 0.025           # a moved graphic keeps this gap from the zone
CLEAR_PENALTY = 0.15        # solver cost of a spot that only grazes a zone
SHRINK_COST = 0.8           # solver cost per unit of size given up
SHRINK_STEPS = (0.95, 0.9, 0.85, 0.8, 0.75)   # a size/width step never goes below 75%
NEAR_S = 2.0                # an index sample this close speaks for a moment
FILL_S = 4.0                # a measured moment speaks for nearby track times
MOMENT_EVERY_S = 0.8        # evidence moments per window (exact frames)
MAX_MOMENTS = 6
TRACK_STEP_S = 0.1          # geometry is evaluated this often
MAX_TRACK = 90
ENTRANCE_S = 0.25           # probe samples before this are entrance motion

# Templates that never move: full-frame transitions and callouts whose job
# is to point AT something (they may target the face on purpose).
EXEMPT_CATEGORIES = frozenset(("transition", "texture"))
EXEMPT_TEMPLATES = frozenset(("arrow_callout", "circle_highlight",
                              "focus_spotlight", "caption_motion",
                              # W2 2D: full-frame b-roll (covers by design)
                              "still_motion",
                              # Wave 3: elements that live ON the person or
                              # the world (embers off the outline, an orbit
                              # round the head) and the device stage that
                              # owns the frame — never pushed off a face
                              "el_orbit", "el_particles", "el_pictogram",
                              "el_shapes", "el_sprites", "device_stage"))
HORIZONTAL_KEYS = ("align", "side")

# ── captions ──────────────────────────────────────────────────────────────
CAPTION_PENALTY = 0.2       # solver cost of ink on a caption block
# ...or this, when only the stored box (cover + pad, as the caption plan
# sees it: caption_obstacle) touches one: the plan then has to move or
# overlap the captions, but a scrim's core grazing them is far less than
# type sitting on them, and never worth a long move or a face graze.
CAPTION_NEAR_PENALTY = 0.05
# ...plus this wherever the caption plan would find NO band clear of the
# graphic and the face for those captions (caption_room): they stay on it or
# go mute. Worth a size step or a short move — a counter under the chin that
# leaves the captions a band beats a bigger one they have to touch.
CAPTION_NO_ROOM_PENALTY = 0.2
# ...and up to this for a spot whose ink lies over SCENE TEXT (round 7: a
# shirt print, a sign, a laptop's stickers — caption_place.scene_boxes), in
# proportion to the share of the graphic it covers: type on type is the
# busiest place in the frame, so a move that has the choice takes the calm
# spot; it never outweighs a face, the safe area or the captions.
SCENE_PENALTY = 0.12


# ── boxes ─────────────────────────────────────────────────────────────────

def area(b):
    return max(0.0, b[2] - b[0]) * max(0.0, b[3] - b[1])


def inter(a, b):
    return area((max(a[0], b[0]), max(a[1], b[1]), min(a[2], b[2]), min(a[3], b[3])))


def shift(b, dx, dy):
    return (b[0] + dx, b[1] + dy, b[2] + dx, b[3] + dy)


def scale_about(b, f):
    cx, cy = (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0
    hw, hh = (b[2] - b[0]) * f / 2.0, (b[3] - b[1]) * f / 2.0
    return (cx - hw, cy - hh, cx + hw, cy + hh)


def grow(b, m):
    return (b[0] - m, b[1] - m, b[2] + m, b[3] + m)


def union(boxes):
    boxes = [b for b in boxes if b]
    if not boxes:
        return None
    return (min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes))


def rounded(b, n=3):
    return [round(float(v), n) for v in b]


def _clip(z, f):
    """A zone clipped to the picture the face is seen in (a face entry may
    carry that rect as its last four numbers: a card or a letterboxed
    picture shows no face outside it)."""
    if len(f) < 8:
        return z
    c = f[4:8]
    return (max(z[0], c[0]), max(z[1], c[1]), min(z[2], c[2]), min(z[3], c[3]))


def face_zone(f):
    w, h = f[2] - f[0], f[3] - f[1]
    return _clip((f[0] - FACE_PAD[0] * w, f[1] - FACE_PAD[1] * h,
                  f[2] + FACE_PAD[2] * w, f[3] + FACE_PAD[3] * h), f)


def mouth_zone(f):
    w, h = f[2] - f[0], f[3] - f[1]
    return _clip((f[0] + MOUTH[0] * w, f[1] + MOUTH[1] * h,
                  f[2] - MOUTH[2] * w, f[3] - MOUTH[3] * h), f)


def chin_zone(f):
    """The chin: the lower middle of the face box down to its padded
    bottom. Type there reads as 'on his chin' (the Oct 11 run: a grid over
    the chin for 3.8 s, a payoff '1' grazing it through the hold) although
    it covers too little of the whole face zone to count as on the face."""
    w, h = f[2] - f[0], f[3] - f[1]
    return _clip((f[0] + CHIN[0] * w, f[3] - CHIN[1] * h,
                  f[2] - CHIN[2] * w, f[3] + CHIN[3] * h), f)


def portrait(W, H):
    return float(H) / max(1.0, float(W)) >= PORTRAIT_MIN


def safe_issues(box, W, H):
    """What of the vertical-feed safe area a box leaves ([] = inside, and
    always [] off a portrait frame)."""
    if not box or not portrait(W, H):
        return []
    x0, y0, x1, y1 = box
    out = []
    if x0 < SAFE_X0 - EDGE_TOL or x1 > SAFE_X1 + EDGE_TOL:
        out.append("side")
    if x1 > RAIL_X1 + EDGE_TOL and y1 > RAIL_Y0 and y0 < RAIL_Y1:
        out.append("rail")
    if y1 > SAFE_Y1 + EDGE_TOL:
        out.append("bottom")
    if y0 < SAFE_Y0 - EDGE_TOL:
        out.append("top")
    return out


def watermark_zone(W=1080, H=1920, anchor_y=None, pad=0.01):
    """The free-tier watermark's box on a W x H output, in fractions: the
    mark's ink (EDITED USING / the robot and Valmera AI / valmera.io,
    renderer.watermark_geometry -> brandmark.layout), padded by ``pad``. A
    reserved zone for text placement (band planner, captions, graphics,
    cards): a free-tier final burns the mark there, over the program -- in
    the BRAND SLOT on a vertical feed since v7 (top 12.5%, right edge at x
    0.905: below the Shorts/TikTok/Reels top controls), the top-right corner
    on other ratios. Read-only -- the mark itself never moves for a layout;
    the layout moves. ``anchor_y``: renderer.watermark_anchor_y (lower,
    scene or the legacy corner), None for the slot."""
    import renderer
    x0, y0, x1, y1 = renderer.watermark_geometry(int(W), int(H), anchor_y)["ink"]
    W, H = float(W), float(H)
    return [round(max(0.0, x0 / W - pad), 4), round(max(0.0, y0 / H - pad), 4),
            round(min(1.0, x1 / W + pad), 4), round(min(1.0, y1 / H + pad), 4)]


# Clear space between the mark's reserved zone and a card (or a stack
# panel) set below it: a card's top edge never meets the mark.
CARD_GAP = 0.012


def mark_floor(W=1080, H=1920):
    """The lowest edge of the mark's reserved zone (frame fraction): the
    highest a full-width band line, a card or a panel may start (the band
    planner, the card rows, the stack and archival windows read it here)."""
    z = mark_zone(W, H)
    return float(z[3]) if z else 0.0


def card_top(W=1080, H=1920, band=0.0):
    """The highest a picture card's top may sit under the mark (and under a
    headline band ``band`` tall above the card): mark_floor + band + gap."""
    return round(mark_floor(W, H) + float(band) + CARD_GAP, 4)


# A graphic may not lay ink on the free-tier corner mark's reserved box
# (the brand slot since v7): the mark is burned over the program on a free-
# tier final and stays exactly as it is, so type there collides with it (Oct
# 11 run, s06: a band lockup at y 0.178 rendered over the mark from y 0.076,
# no warning).
# Persistent band headlines are laid out around it by band_type and are not
# judged here. MARK_HIT: share of the reserved box a graphic may cover.
MARK_HIT = 0.03
_MARK = {}


def mark_zone(W, H):
    """The corner mark's reserved box at W x H (watermark_zone), cached."""
    key = (int(W), int(H))
    if key not in _MARK:
        try:
            _MARK[key] = tuple(watermark_zone(int(W), int(H)))
        except Exception:  # noqa: BLE001 — no geometry: nothing reserved
            _MARK[key] = None
    return _MARK[key]


def on_mark(box, zone):
    return bool(box and zone) and inter(box, zone) > MARK_HIT * area(zone)


def _crosses(box, zone, margin=0.015):
    """A window (card, panel) whose EDGE runs through the zone: it meets
    the zone without holding it whole inside (with ``margin``)."""
    if inter(box, zone) <= 1e-6:
        return False
    return not (box[0] <= zone[0] - margin and box[1] <= zone[1] - margin
                and box[2] >= zone[2] + margin and box[3] >= zone[3] + margin)


def slot_occupied(edl, W=1080, H=1920):
    """What of this EDL's own layout occupies the brand slot ('' = nothing):
    a band headline (its band or a kicker set beside the mark), a graphic's
    stored footprint (the keep-out's box), or a picture card / stack panel
    whose edge crosses it. Every layout written since v7 keeps clear of the
    slot; an EDL laid out around the v6 corner (the band from y 0.128, a
    4:5 card from y 0.13) keeps that corner on re-export
    (renderer.watermark_anchor_y), so the mark never lands on its type."""
    zone = mark_zone(W, H)
    if not zone or not edl:
        return ""
    import motion_templates
    ar = float(W) / float(H)
    try:
        import render_qc
        picture = render_qc.PICTURE_TEMPLATES
    except Exception:  # noqa: BLE001
        picture = ()
    for it in (edl.get("motion") or []):
        if not isinstance(it, dict):
            continue
        p = it.get("params") or {}
        if motion_templates.persistent(it):
            try:
                y, h = float(p["y"]), float(p["height"])
                band = (0.06, y - h / 2.0, 0.94, y + h / 2.0)
            except (KeyError, TypeError, ValueError):
                band = None
            boxes = [band] if band else []
            try:
                import band_type
                kb = band_type.kicker_box(p, W, H)
                if kb:
                    boxes.append(tuple(kb))
            except Exception:  # noqa: BLE001
                pass
            for b in boxes:
                if on_mark(b, zone):
                    return f"band headline '{it.get('id')}'"
            continue
        if it.get("layer") == "behind_subject" or it.get("template") in picture:
            continue
        fp = it.get("footprint") or {}
        box, far = fp.get("box"), fp.get("ar")
        try:
            if box and far and abs(float(far) - ar) < 0.02 and on_mark(box, zone):
                return f"graphic '{it.get('id')}'"
        except (TypeError, ValueError):
            continue
    try:
        import picture_cards
        cards = ((edl.get("effects") or {}).get("picture_cards")) or []
        for cd in cards:
            if not isinstance(cd, dict):
                continue
            for b in picture_cards.card_boxes(cd):
                if _crosses([float(v) for v in b], zone):
                    return f"picture card '{cd.get('id') or 'card'}'"
    except Exception:  # noqa: BLE001 — an unreadable card: judged clear
        pass
    return ""


def card_slot_notes(edl, W, H, before=None):
    """NOTEs for every picture card (or stack panel) whose edge runs
    through the brand slot on a vertical-feed frame ([] when none, or when
    ``before`` already had that card with the same box: only a write that
    places or moves a card is told). A card crossing the slot makes a
    free-tier export keep the mark in the old corner (slot_occupied)."""
    zone = mark_zone(W, H)
    if not zone or not portrait(W, H):
        return []
    try:
        import picture_cards
    except Exception:  # noqa: BLE001
        return []
    old = {}
    for cd in (((before or {}).get("effects") or {}).get("picture_cards") or []):
        if isinstance(cd, dict):
            old[cd.get("id")] = picture_cards.card_boxes(cd)
    out = []
    for cd in (((edl or {}).get("effects") or {}).get("picture_cards") or []):
        if not isinstance(cd, dict):
            continue
        try:
            boxes = [[float(v) for v in b] for b in picture_cards.card_boxes(cd)]
        except (KeyError, TypeError, ValueError):
            continue
        if old.get(cd.get("id")) == boxes:
            continue
        hit = next((b for b in boxes if _crosses(b, zone)), None)
        if hit is None:
            continue
        out.append(
            f"NOTE (corner mark): card '{cd.get('id')}' runs its edge through the "
            f"corner mark's brand slot (top-right, x {zone[0]:.2f}-{zone[2]:.2f}, y "
            f"{zone[1]:.3f}-{zone[3]:.3f}; its box is "
            f"[{', '.join(f'{v:g}' for v in hit)}]). A free-tier export then keeps "
            "the mark in the old corner, under the platforms' top controls. Set its "
            f"top at y {card_top(W, H):.3f} or lower (with a headline band, "
            f"{card_top(W, H, band=0.10):.3f}), or a full-width card's top at y "
            f"{max(0.0, zone[1] - 0.015):.2f} or higher with the mark inside the "
            "picture. The mark never moves.")
    return out


def hud_mark_params(item, out_w, out_h, fps=None):
    """The HUD's ``mark`` param for this canvas (motion_templates.DERIVED):
    the reserved zone of the mark the render burns now, never the one the
    item was written against."""
    return {"mark": [str(v) for v in watermark_zone(int(out_w), int(out_h))]}


def mark_issue_text(W=1080, H=1920):
    z = mark_zone(W, H)
    where = (f"x {z[0]:.2f}-{z[2]:.2f}, y {z[1]:.3f}-{z[3]:.3f}" if z
             else "the top-right brand slot")
    return f"lay on the free-tier corner mark's reserved box (top-right, {where})"


class _IssueText(dict):
    """ISSUE_TEXT with the mark's line read from the live zone, so the words
    an agent reads never drift from the box the keep-out tests."""

    def __getitem__(self, key):
        if key == "mark":
            return mark_issue_text()
        return dict.__getitem__(self, key)


ISSUE_TEXT = _IssueText({
    "mark": "lay on the free-tier corner mark's reserved box",
    "side": "reached into the 6% side margins",
    "rail": "ran into the platform's right button rail (x > 0.88 between y 0.5 and 0.85)",
    "bottom": "sat in the bottom UI band (below y 0.80)",
    "top": "sat in the top UI band (above y 0.06)",
})


# ── faces on a source frame ───────────────────────────────────────────────

def _cv():
    try:
        import cv2
        return cv2
    except Exception:
        return None


# One cascade set per thread (as spatial.py keeps them): an OpenCV
# CascadeClassifier is not safe to share between threads, and agent lanes
# run tool calls on several.
_CASCADES = threading.local()
_RANK = {"alt2": 0, "front": 1, "profile": 2}


def _cascades(cv2):
    cached = getattr(_CASCADES, "c", None)
    if cached is None:
        out = []
        try:
            base = cv2.data.haarcascades
        except Exception:
            base = None
        for kind, name in (("front", "haarcascade_frontalface_default.xml"),
                           ("alt2", "haarcascade_frontalface_alt2.xml"),
                           ("profile", "haarcascade_profileface.xml")):
            path = os.path.join(base, name) if base else ""
            try:
                c = cv2.CascadeClassifier(path) if os.path.exists(path) else None
            except Exception:
                c = None
            if c is not None and not c.empty():
                out.append((kind, c))
        _CASCADES.c = cached = out
    return cached


def _iou(a, b):
    i = inter(a, b)
    return i / max(1e-9, area(a) + area(b) - i)


def filter_faces(found):
    """[(box, support)] -> the speaker-candidate boxes, largest first.

    A cascade fires on hands, collars and background patches. What survives:
    boxes at least 40% of the largest face's width (a background face is not
    the one a graphic must avoid), backed by two detectors unless it is the
    largest or the highest box, and not stacked under a kept face (a chest or
    a hand below the chin is not a second head — however big it is). Two
    faces at most."""
    rows = sorted(((tuple(float(v) for v in b), int(s)) for b, s in found
                   if b and b[2] > b[0] and b[3] > b[1]),
                  key=lambda r: -area(r[0]))
    if not rows:
        return []
    wmax = rows[0][0][2] - rows[0][0][0]
    top = min(r[0][1] for r in rows)
    cands = [b for i, (b, s) in enumerate(rows)
             if b[2] - b[0] >= 0.4 * wmax and (i == 0 or s >= 2 or b[1] == top)]
    kept = []
    for b in sorted(cands, key=lambda b: b[1]):          # top first
        w = b[2] - b[0]
        if any(min(b[2], k[2]) - max(b[0], k[0]) >= 0.5 * min(w, k[2] - k[0])
               and b[1] >= k[1] + 0.5 * (k[3] - k[1]) for k in kept):
            continue
        kept.append(b)
    return sorted(kept, key=lambda b: -area(b))[:2]


# ── YuNet on the exact frame (Wave 1 integration, "measured on frames") ──
# The cascades' "tightest detector" box stops anywhere from the lower lip to
# the neck: on twelve frames of the Oct 11 run's source and the footage
# library its bottom ran 0.026-0.07 of the frame ABOVE the real chin on
# profile and three-quarter views (the run's "chin missed by 0.03"; type
# landed on the chin in five of ten shorts). YuNet's box bottom sat within
# 0.01 of the chin on the same frames, and its landmarks give the chin
# directly: the chin's underside lies YUNET_CHIN_K of the eye-to-mouth
# distance below the mouth (0.59-0.70 measured; 0.72 keeps a margin). The
# model (0.23 MB, MIT) is baked into every lane that writes graphics.
YUNET_CHIN_K = 0.72
YUNET_SCORE = 0.6
_YUNET = threading.local()


def _yunet_detector(cv2, w, h):
    """A FaceDetectorYN for w x h frames (one per thread and size), or
    None when this lane has no YuNet model."""
    try:
        import config
        path = getattr(config, "YUNET_MODEL", "")
    except Exception:  # noqa: BLE001
        path = ""
    if not path or not os.path.exists(path) or \
            not hasattr(cv2, "FaceDetectorYN"):
        return None
    cache = getattr(_YUNET, "d", None)
    if cache is None:
        _YUNET.d = cache = {}
    key = (path, int(w), int(h))
    if key not in cache:
        try:
            cache[key] = cv2.FaceDetectorYN.create(
                path, "", (int(w), int(h)), YUNET_SCORE, 0.3, 50)
        except Exception:  # noqa: BLE001
            cache[key] = None
    return cache[key]


def yunet_detect(img):
    """[(box, score)] of the faces YuNet finds on a BGR image (fractions
    of the frame; the box's bottom pushed down to the landmark chin when
    the box stops above it), or None when YuNet cannot run here."""
    cv2 = _cv()
    if cv2 is None or img is None:
        return None
    h, w = img.shape[:2]
    det = _yunet_detector(cv2, w, h)
    if det is None:
        return None
    try:
        _ok, faces = det.detect(img)
    except Exception:  # noqa: BLE001
        return None
    out = []
    for f in faces if faces is not None else ():
        x, y, bw, bh = (float(v) for v in f[:4])
        eye_y = (float(f[5]) + float(f[7])) / 2.0
        mouth_y = (float(f[11]) + float(f[13])) / 2.0
        chin = mouth_y + YUNET_CHIN_K * max(0.0, mouth_y - eye_y)
        y1 = max(y + bh, chin)
        out.append(((min(1.0, max(0.0, x / w)), min(1.0, max(0.0, y / h)),
                     min(1.0, max(0.0, (x + bw) / w)),
                     min(1.0, max(0.0, y1 / h))), float(f[14])))
    return out


def detect_faces(path, width=480):
    """High-recall face boxes (fractions of the frame) on one image.

    YuNet first (yunet_detect: the chin measured, not guessed), where the
    lane has the model; the cascades below when it has not, or when YuNet
    sees no face (a keep-out that misses a face is the failure it exists to
    prevent).

    The index's sidecar runs one frontal cascade at 360 px (the profile
    cascade only when that finds nothing) and misses most three-quarter
    views: on the Thiel showcase it found a face in 8 of 67 frames. A
    keep-out that misses a face is the failure it exists to prevent, so
    this pass runs the frontal, alt2 and profile cascades and the profile
    MIRRORED (it only knows one direction) at 480 px, clusters the hits
    and filters body false positives (filter_faces): 67 of 67 there.

    None (not []) when it cannot measure — no OpenCV, no cascades, an
    unreadable frame — so the caller asks the index instead of reading the
    failure as "no face here"."""
    cv2 = _cv()
    if cv2 is None:
        return None
    img = cv2.imread(path)
    if img is None:
        return None
    h, w = img.shape[:2]
    if w != width:
        img = cv2.resize(img, (width, max(1, int(round(h * width / float(w))))))
        h, w = img.shape[:2]
    yun = yunet_detect(img)
    if yun:
        return [rounded(b, 4) for b in filter_faces(
            [(b, 2 if sc >= 0.8 else 1) for b, sc in yun])]
    if not _cascades(cv2):
        return [] if yun is not None else None
    gray = cv2.equalizeHist(cv2.cvtColor(img, cv2.COLOR_BGR2GRAY))
    flipped = cv2.flip(gray, 1)
    ms = (max(24, w // 20), max(24, w // 20))
    hits = []                        # (box, detector rank: 0 = tightest)
    for kind, c in _cascades(cv2):
        passes = [(gray, False)] + ([(flipped, True)] if kind == "profile" else [])
        for g, mirror in passes:
            try:
                found = c.detectMultiScale(g, scaleFactor=1.1, minNeighbors=4, minSize=ms)
            except Exception:
                continue
            for x, y, bw, bh in found:
                x0, x1 = (w - x - bw, w - x) if mirror else (x, x + bw)
                hits.append(((x0 / w, y / h, x1 / w, (y + bh) / h), _RANK[kind]))
    clusters = []                    # [first (largest) box, members]
    for b, rank in sorted(hits, key=lambda r: -area(r[0])):
        cx, cy = (b[0] + b[2]) / 2.0, (b[1] + b[3]) / 2.0
        home = next((c for c in clusters if _iou(c[0], b) >= 0.3 or
                     (c[0][0] <= cx <= c[0][2] and c[0][1] <= cy <= c[0][3])), None)
        if home is None:
            clusters.append([b, [(b, rank)]])
        else:
            home[1].append((b, rank))
    # A cluster's box comes from its TIGHTEST detector (brow to chin): the
    # default frontal box of a close-up reaches the neck and a profile box
    # the hair (measured on the showcase close-ups: +0.05-0.07 of the frame
    # below the chin), and a union or mean of them drags the zone down
    # across the chest band where a graphic should go.
    found = []
    for _b, ms in clusters:
        best = min(r for _m, r in ms)
        tight = [m for m, r in ms if r == best]
        found.append((tuple(sum(m[i] for m in tight) / len(tight) for i in range(4)), len(ms)))
    return [rounded(b, 4) for b in filter_faces(found)]


# ── source -> output geometry ─────────────────────────────────────────────

class Geometry:
    """Where a SOURCE-frame box lands on the OUTPUT canvas at a program
    second: the frame fit (crop/pad, focus and focus track, picture), the
    shared camera's zoom, then any active picture card. Mirrors what the
    render does (plate.Probe uses the same three stages for luma)."""

    def __init__(self, edl, video, W, H, out_duration, zooms=None):
        self.sw, self.sh = float(video["width"]), float(video["height"])
        frame = edl.get("frame") if isinstance(edl.get("frame"), dict) else {}
        self.mode = (frame or {}).get("mode") or "crop"
        self.focus = ((frame or {}).get("focus_x"), (frame or {}).get("focus_y"))
        self.track = (frame or {}).get("focus_track") or []
        self.picture = (frame or {}).get("picture")
        # a crop that FOLLOWS the speaker (worker/follow.py): the window's
        # centre at each source moment, so faces stay where the follow put
        # them
        import follow
        self.follow = follow.frame_spans(edl)
        self.W, self.H = int(W), int(H)
        fx = edl.get("effects") or {}
        # the camera as it renders (renderer.camera_zooms: edges near a cut
        # held through it) when the caller has it, else the authored zooms
        self.zooms = list(zooms) if zooms is not None else (fx.get("zooms") or [])
        self.cards = fx.get("picture_cards") or []
        self.out_duration = float(out_duration)

    def _frame_at(self, src_t):
        focus, mode = self._static_frame_at(src_t)
        if self.follow and mode == "crop":
            import follow
            span = follow.span_at(self.follow, src_t)
            if span:
                return follow.centre_at(span, src_t), mode
        return focus, mode

    def _static_frame_at(self, src_t):
        for sp in self.track:
            try:
                if float(sp.get("t0", 0)) <= src_t <= float(sp.get("t1", 0)):
                    fx, fy = sp.get("x"), sp.get("y")
                    mode = sp.get("mode") or self.mode
                    if fx is None and fy is None:
                        return self.focus, mode
                    return ((fx if fx is not None else self.focus[0],
                             fy if fy is not None else self.focus[1]), mode)
            except (TypeError, ValueError, AttributeError):
                continue
        return self.focus, self.mode

    def to_output(self, prog_t, src_t, box):
        """The face box on the canvas (unclipped, so its zone keeps the
        face's own proportions) followed by the rect of the canvas where
        that picture is visible — (x0, y0, x1, y1, cx0, cy0, cx1, cy1) —
        or None when none of the face is visible. (A stacked card can show
        one face in several panels: to_outputs lists them all.)"""
        outs = self.to_outputs(prog_t, src_t, box)
        return outs[0] if outs else None

    def to_outputs(self, prog_t, src_t, box):
        """Every place the face is visible on the canvas, as to_output
        entries: one, none, or one per panel of a stacked source card."""
        card = self._source_card_at(prog_t)
        if card is not None:
            return self._source_card_outputs(card, prog_t, box, src_t)
        out = self._program_output(prog_t, src_t, box)
        return [out] if out else []

    def _source_card_at(self, prog_t):
        import picture_cards
        for card in self.cards:
            try:
                if float(card["start"]) <= prog_t < float(card["end"]) \
                        and picture_cards.source_fed(card):
                    return card
            except (KeyError, TypeError, ValueError):
                continue
        return None

    def _source_card_outputs(self, card, prog_t, box, src_t=None):
        """A source-fed card (picture_cards.layout_filter) draws its SOURCE
        rect straight onto its box — no frame crop, no program card fit —
        and the camera then moves the composed canvas (a stacked card's
        windows are cut out of every zoom); the card shows its box of it.
        A re-aimed card (source_track) shows the rect of the shot at
        ``src_t``."""
        import picture_cards
        import renderer   # lazy: the renderer imports the caption track
        panels = picture_cards.card_panels(card, src_t)
        z, cx, cy = 1.0, 0.5, 0.5
        if len(panels) == 1:
            z, cx, cy = renderer.zoom_state_at(self.zooms, prog_t, self.out_duration,
                                               size=(self.W, self.H))
        vx, vy = (1.0 - 1.0 / z) * cx, (1.0 - 1.0 / z) * cy

        def zm(r):
            if z <= 1.0001:
                return tuple(r)
            return ((r[0] - vx) * z, (r[1] - vy) * z, (r[2] - vx) * z, (r[3] - vy) * z)
        out = []
        for pbox, rect in panels:
            try:
                rect = picture_cards.match_rect(rect, pbox, self.sw, self.sh, self.W, self.H)
                kx = (pbox[2] - pbox[0]) / (rect[2] - rect[0])
                ky = (pbox[3] - pbox[1]) / (rect[3] - rect[1])
            except (TypeError, ValueError, ZeroDivisionError):
                continue

            def place(r):
                return (pbox[0] + (r[0] - rect[0]) * kx, pbox[1] + (r[1] - rect[1]) * ky,
                        pbox[0] + (r[2] - rect[0]) * kx, pbox[1] + (r[3] - rect[1]) * ky)
            b = zm(place(box))
            # a single card shows the source around its rect at the same
            # scale (a zoom reveals it); a stack panel shows its rect alone
            seen = zm(place((0.0, 0.0, 1.0, 1.0))) if len(panels) == 1 else tuple(pbox)
            clip = (max(seen[0], pbox[0], 0.0), max(seen[1], pbox[1], 0.0),
                    min(seen[2], pbox[2], 1.0), min(seen[3], pbox[3], 1.0))
            if min(b[2], clip[2]) <= max(b[0], clip[0]) or min(b[3], clip[3]) <= max(b[1], clip[1]):
                continue
            out.append(tuple(b) + tuple(clip))
        return out

    def _program_output(self, prog_t, src_t, box):
        import renderer   # lazy: the renderer imports the caption track
        focus, mode = self._frame_at(src_t)
        src, dest = renderer.picture_mapping(self.sw, self.sh, self.W, self.H,
                                             mode, focus, self.picture)
        sx = (dest[2] - dest[0]) / (src[2] - src[0])
        sy = (dest[3] - dest[1]) / (src[3] - src[1])
        b = (dest[0] + (box[0] - src[0]) * sx, dest[1] + (box[1] - src[1]) * sy,
             dest[0] + (box[2] - src[0]) * sx, dest[1] + (box[3] - src[1]) * sy)
        clip = tuple(dest)
        z, cx, cy = renderer.zoom_state_at(self.zooms, prog_t, self.out_duration,
                                           size=(self.W, self.H))
        if z > 1.0001:
            vx, vy = (1.0 - 1.0 / z) * cx, (1.0 - 1.0 / z) * cy

            def zm(r):
                return ((r[0] - vx) * z, (r[1] - vy) * z, (r[2] - vx) * z, (r[3] - vy) * z)
            b, clip = zm(b), zm(clip)
        for card in self.cards:
            try:
                if not float(card["start"]) <= prog_t < float(card["end"]):
                    continue
                if (card.get("source") or card.get("panels")):
                    continue          # source cards: _source_card_outputs
                fit = self._card_fit(card)
            except (KeyError, TypeError, ValueError):
                continue
            if fit is None:
                return None
            b, clip = fit(b), fit(clip)
            bx = card["box"]
            clip = (max(clip[0], bx[0]), max(clip[1], bx[1]), min(clip[2], bx[2]), min(clip[3], bx[3]))
        clip = (max(0.0, clip[0]), max(0.0, clip[1]), min(1.0, clip[2]), min(1.0, clip[3]))
        if min(b[2], clip[2]) <= max(b[0], clip[0]) or min(b[3], clip[3]) <= max(b[1], clip[1]):
            return None
        return tuple(b) + tuple(clip)

    def _card_fit(self, card):
        """The affine map of the program into a picture card's box (cover
        crop by default, contain for fit='pad'), or None for a degenerate
        card. The caller clips to the card."""
        sr = self.picture or (0.0, 0.0, 1.0, 1.0)
        bx = card["box"]
        W, H = float(self.W), float(self.H)
        sw, sh = (sr[2] - sr[0]) * W, (sr[3] - sr[1]) * H
        bw, bh = (bx[2] - bx[0]) * W, (bx[3] - bx[1]) * H
        if sw <= 0 or sh <= 0 or bw <= 0 or bh <= 0:
            return None
        k = (max if (card.get("fit") or "crop") == "crop" else min)(bw / sw, bh / sh)
        ox, oy = (sw * k - bw) / 2.0, (sh * k - bh) / 2.0

        def fit(r):
            return ((bx[0] * W + (r[0] * W - sr[0] * W) * k - ox) / W,
                    (bx[1] * H + (r[1] * H - sr[1] * H) * k - oy) / H,
                    (bx[0] * W + (r[2] * W - sr[0] * W) * k - ox) / W,
                    (bx[1] * H + (r[3] * H - sr[1] * H) * k - oy) / H)
        return fit


# ── the face over a program window ────────────────────────────────────────

def _segment_of(tl, src_t):
    for s, e in tl.segs:
        if s - 1e-6 <= src_t <= e + 1e-6:
            return (s, e)
    return None


def _shot_at(shots, t):
    for sh in shots or []:
        try:
            if float(sh["start"]) - 1e-6 <= t < float(sh["end"]) + 1e-6:
                return sh.get("id", (sh["start"], sh["end"]))
        except (KeyError, TypeError, ValueError, AttributeError):
            continue
    return None


def _index_faces(index, src_t, seg):
    """Faces of the nearest index spatial sample in the same kept segment
    and source shot within NEAR_S, filtered like a measured frame; None when
    no sample speaks for the moment."""
    samples = ((index or {}).get("spatial") or {}).get("samples") or []
    shots = (index or {}).get("shots") or []
    here = _shot_at(shots, src_t)
    best = None
    for s in samples:
        try:
            t = float(s["t"])
        except (KeyError, TypeError, ValueError):
            continue
        if abs(t - src_t) > NEAR_S or (seg and not seg[0] - 1e-6 <= t <= seg[1] + 1e-6):
            continue
        if shots and _shot_at(shots, t) != here:
            continue
        if best is None or abs(t - src_t) < abs(best[0] - src_t):
            best = (t, s)
    if best is None:
        return None
    return filter_faces([(b, 1) for b in best[1].get("faces") or []])


def yunet_faces(index, src_t):
    """Faces of the ready faces.yunet sidecar sample nearest ``src_t``
    (within NEAR_S), filtered like a measured frame; None when the flag is
    off or no ready sidecar speaks for the moment (Wave 0 track 0A).

    A read only: a write never waits on, or launches, analysis here. YuNet
    is one detector, so a box counts as two-detector support (filter_faces)
    only when it is confident (score >= 0.8)."""
    import config
    if not getattr(config, "YUNET_KEEPOUT", False):
        return None
    try:
        import sidecars
        sha = sidecars.index_source_sha(index)
        video = (index or {}).get("video") or {}
        if not sha or not video.get("duration"):
            return None
        shots = [s.get("start") for s in (index or {}).get("shots") or []
                 if isinstance(s, dict)]
        got = sidecars.faces_near(sha, shots, float(video["duration"]),
                                  float(src_t), near_s=NEAR_S)
    except Exception:  # noqa: BLE001 — the index samples are a fine fallback
        return None
    if got is None:
        return None
    return filter_faces([(b, 2 if score >= 0.8 else 1) for b, score in got])


def _agrees(a, b):
    cx, cy = (a[0] + a[2]) / 2.0, (a[1] + a[3]) / 2.0
    return _iou(a, b) >= 0.2 or (b[0] <= cx <= b[2] and b[1] <= cy <= b[3])


def _consistent(moments):
    """Drop a box no other moment of the same take agrees with while those
    moments do see a face (a lone hand or collar where the cascade missed
    the head, e.g. Thiel at 860.3 s), and a box stacked under a face the
    other moments agree on."""
    # Resolve single-frame false positives first. A stray box above a real
    # face must not then suppress that face in every other moment merely
    # because it looks like a head above a collar (p5563's opening title).
    supported = []
    for i, (t, key, faces) in enumerate(moments):
        peers = [b for j, (_t, k, fs) in enumerate(moments) if j != i and k == key for b in fs]
        if not peers or not faces:
            supported.append((t, key, faces))
            continue
        supported.append((t, key, [b for b in faces if any(_agrees(b, p) for p in peers)]))
    out = []
    for i, (t, key, faces) in enumerate(supported):
        peers = [b for j, (_t, k, fs) in enumerate(supported) if j != i and k == key for b in fs]
        kept = []
        for b in faces:
            w = b[2] - b[0]
            if any(min(b[2], p[2]) - max(b[0], p[0]) >= 0.5 * min(w, p[2] - p[0])
                   and b[1] >= p[1] + 0.5 * (p[3] - p[1]) for p in peers
                   if not _agrees(p, b)):
                continue
            kept.append(b)
        out.append((t, key, kept))
    return out


def _still_moves(edl):
    """The camera moves over a project still that replace the picture (a
    ken_burns or parallax depth effect with an asset source, as
    restyle_video lays the customer's photograph): [(start, end, item)]."""
    out = []
    for it in edl.get("fx") or []:
        try:
            if not isinstance(it, dict) or it.get("type") != "depth" \
                    or it.get("kind") not in ("ken_burns", "parallax") \
                    or (it.get("source") or {}).get("kind") != "asset":
                continue
            out.append((float(it["start"]), float(it["end"]), it))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _still_as_cover(item, W, H):
    """A still move as the cover picture picture_face_boxes reads: its crop
    is the frame-shaped window around the move's focus (the measured
    subject), or the whole still when the move contains it."""
    move = item.get("move") or {}
    out = {"fit": "cover", "faces": item.get("faces"), "picture_ar": item.get("picture_ar")}
    if move.get("fit") == "contain":
        out["fill"] = "contain"
        return out
    try:
        a_img, a_out = float(item.get("picture_ar") or 0), float(W) / float(H)
        fx, fy = move.get("focus_x"), move.get("focus_y")
        if a_img > 0 and fx is not None and fy is not None:
            wf, hf = (a_out / a_img, 1.0) if a_img >= a_out else (1.0, a_img / a_out)
            cx = min(max(float(fx), wf / 2.0), 1.0 - wf / 2.0)
            cy = min(max(float(fy), hf / 2.0), 1.0 - hf / 2.0)
            out["source_crop"] = (cx - wf / 2.0, cy - hf / 2.0, cx + wf / 2.0, cy + hf / 2.0)
    except (TypeError, ValueError, ZeroDivisionError):
        pass
    return out


def _cover_windows(edl):
    """Program windows where an opaque overlay replaces the picture (a b-roll
    cutaway with fit 'cover' or 'picture'), or a camera move over a project
    still does: the speaker is not on screen."""
    out = [(a, b) for a, b, _it in _still_moves(edl)]
    for o in edl.get("overlays") or []:
        try:
            if o.get("fit") not in ("cover", "picture") or o.get("screen"):
                continue
            op = o.get("opacity")
            if isinstance(op, (int, float)) and not isinstance(op, bool) and op < 0.9:
                continue
            a = float(o.get("start") or 0.0)
            out.append((a, a + float(o.get("duration_s") or 0.0)))
        except (TypeError, ValueError, AttributeError):
            continue
    return out


def picture_face_boxes(item, W, H, frame=None):
    """The faces an opaque cover picture shows, in OUTPUT fractions: the
    picture's own measured faces (``item['faces']``, fractions of the whole
    picture, with its aspect ``picture_ar``) mapped through what the render
    does to it — source_crop, then a cover crop of its rectangle or, with
    fill 'contain', the whole picture fitted inside it. A contained picture
    with no measured face IS the subject (the customer's photo shown whole,
    p5740's cartoon still), so its displayed rectangle stands for the face:
    titles and captions take the blurred bands around it, as a vertical feed
    lays out a wide photo. [] when the picture carries neither."""
    faces = (item or {}).get("faces") or []
    try:
        ar = float(item.get("picture_ar") or 0)
    except (TypeError, ValueError):
        ar = 0.0
    contained = item.get("fill") == "contain"
    if not (faces or contained) or ar <= 0 or not W or not H:
        return []
    import renderer   # lazy: the renderer imports the caption track
    picture = (frame or {}).get("picture") if item.get("fit") == "picture" else None
    rx, ry, rw, rh = renderer.picture_pixels(int(W), int(H), picture)
    l, t, r, b = item.get("source_crop") or (0.0, 0.0, 1.0, 1.0)
    crop_ar = ar * (r - l) / max(1e-6, b - t)
    rect_ar = rw / float(max(1, rh))
    if item.get("fill") == "contain":
        vis = (l, t, r, b)
        if crop_ar >= rect_ar:
            dw, dh = rw, rw / crop_ar
        else:
            dw, dh = rh * crop_ar, rh
        dx, dy = rx + (rw - dw) / 2.0, ry + (rh - dh) / 2.0
    else:
        if crop_ar >= rect_ar:       # wider than the rectangle: the sides go
            share = rect_ar / crop_ar
            mid = (l + r) / 2.0
            vis = (mid - (r - l) * share / 2.0, t, mid + (r - l) * share / 2.0, b)
        else:                        # taller: the top and bottom go
            share = crop_ar / rect_ar
            mid = (t + b) / 2.0
            vis = (l, mid - (b - t) * share / 2.0, r, mid + (b - t) * share / 2.0)
        dx, dy, dw, dh = rx, ry, rw, rh
    out = []
    if contained and not faces and (dw < W - 2 or dh < H - 2):
        out.append(tuple(round(v, 4) for v in (dx / W, dy / H, (dx + dw) / W, (dy + dh) / H)))
    for f in faces:
        try:
            x0, y0, x1, y1 = (float(v) for v in f[:4])
        except (TypeError, ValueError):
            continue
        box = [(dx + (x0 - vis[0]) / (vis[2] - vis[0]) * dw) / W,
               (dy + (y0 - vis[1]) / (vis[3] - vis[1]) * dh) / H,
               (dx + (x1 - vis[0]) / (vis[2] - vis[0]) * dw) / W,
               (dy + (y1 - vis[1]) / (vis[3] - vis[1]) * dh) / H]
        box = [min(max(box[0], dx / W), (dx + dw) / W), min(max(box[1], dy / H), (dy + dh) / H),
               min(max(box[2], dx / W), (dx + dw) / W), min(max(box[3], dy / H), (dy + dh) / H)]
        if box[2] - box[0] > 1e-3 and box[3] - box[1] > 1e-3:
            out.append(tuple(round(v, 4) for v in box))
    return out


def _cover_pictures(edl, W, H):
    """[(start, end, rank, faces in output fractions)] of the opaque cover
    overlays, with the faces each one shows (picture_face_boxes; [] when it
    carries none); the renderer draws them in list order, so the
    highest rank is the one on top."""
    out = []
    frame = edl.get("frame") if isinstance(edl.get("frame"), dict) else {}
    # A still's camera move draws under every overlay (the renderer's screen
    # stage comes first): it ranks below them.
    for k, (a, b, it) in enumerate(_still_moves(edl)):
        try:
            out.append((a, b, -1 - k, picture_face_boxes(_still_as_cover(it, W, H), W, H, frame)))
        except (TypeError, ValueError, AttributeError, ZeroDivisionError):
            continue
    for n, o in enumerate(edl.get("overlays") or []):
        try:
            if o.get("fit") not in ("cover", "picture") or o.get("screen"):
                continue
            op = o.get("opacity")
            if isinstance(op, (int, float)) and not isinstance(op, bool) and op < 0.9:
                continue
            a = float(o.get("start") or 0.0)
            out.append((a, a + float(o.get("duration_s") or 0.0),
                        n, picture_face_boxes(o, W, H, frame)))
        except (TypeError, ValueError, AttributeError, ZeroDivisionError):
            continue
    return out


def camera_zooms(edl, index, tl):
    """The zooms as the render plays them (a zoom edge near a program cut
    moved onto it and held through it, renderer.camera_zooms), or the
    authored list when that cannot be worked out."""
    try:
        import renderer
        return renderer.camera_zooms(edl, index, tl)
    except Exception:  # noqa: BLE001 — the authored zooms are a fine guess
        return ((edl.get("effects") or {}).get("zooms") or [])


def face_track(edl, index, W, H, start, end, measure=None):
    """[(program second, [face boxes in output fractions])] across
    [start, end], every TRACK_STEP_S.

    Evidence: a few moments per window (MOMENT_EVERY_S, at most MAX_MOMENTS)
    measured on the exact source frame by ``measure(src_t)`` (None when it
    cannot), else the index's nearest spatial sample. Every track second
    borrows the nearest moment with a face in its own kept segment within
    FILL_S (a cascade that misses one frame of a talking head is a miss,
    not an empty shot) and is mapped through the geometry AT that second,
    so zooms and cards move the face as the viewer sees it. A second under
    an inserted clip or an opaque b-roll overlay that fills the picture
    (fit cover/picture) shows no face."""
    from timeline import Timeline
    video = (index or {}).get("video") or {}
    if not edl.get("keep") or not video.get("width") or not video.get("height") \
            or edl.get("canvas"):
        return []
    tl = Timeline(edl["keep"], edl.get("inserts") or [], edl.get("speed") or [])
    start, end = float(start), min(float(end), tl.out_duration)
    if end - start < 0.05:
        return []
    geo = Geometry(edl, video, W, H, tl.out_duration, zooms=camera_zooms(edl, index, tl))
    span = end - start
    n = int(min(MAX_MOMENTS, max(2, math.ceil(span / MOMENT_EVERY_S) + 1)))
    moments = []
    for i in range(n):
        t = start + span * (i + 0.5) / n
        src = tl.out_to_src(t)
        if src is None:
            continue
        seg = _segment_of(tl, src)
        faces = measure(src) if measure else None
        if faces is None:
            faces = yunet_faces(index, src)
        if faces is None:
            faces = _index_faces(index, src, seg)
        moments.append((t, (seg, _shot_at((index or {}).get("shots"), src)), faces or []))
    moments = _consistent(moments)
    covers = _cover_windows(edl)
    pictures = _cover_pictures(edl, W, H)
    steps = int(min(MAX_TRACK, max(2, math.ceil(span / TRACK_STEP_S) + 1)))
    out = []
    for i in range(steps):
        t = start + span * i / (steps - 1)
        src = tl.out_to_src(t)
        if src is None or any(a <= t < b for a, b in covers):
            # A picture that covers the programme shows ITS faces (p5740:
            # the opening title sat on the face of the supplied photo).
            top = max((p for p in pictures if p[0] <= t < p[1]),
                      key=lambda p: p[2], default=None)
            out.append((t, list(top[3]) if top else []))
            continue
        seg = (_segment_of(tl, src), _shot_at((index or {}).get("shots"), src))
        near = [m for m in moments if m[1] == seg and m[2] and abs(m[0] - t) <= FILL_S]
        if not near:
            out.append((t, []))
            continue
        faces = min(near, key=lambda m: abs(m[0] - t))[2]
        mapped = [m for f in faces for m in geo.to_outputs(t, src, f)]
        out.append((t, mapped))
    return out


def zones_of(track, kind=None):
    """Distinct face zones over a track (near-identical boxes merged), for
    the solver, reports and the stored footprint; kind=mouth_zone gives the
    mouth bands the same way."""
    kind = kind or face_zone
    out = []
    for _t, faces in track:
        for f in faces:
            z = kind(f)
            hit = next((o for o in out if _iou(o, z) >= 0.5), None)
            if hit is None:
                out.append(z)
            else:
                out[out.index(hit)] = union([hit, z])
    return out


def on_face(box, zones, mouths=(), chins=()):
    """The solver's fast version of assess() over merged zones: does a box
    cover a real share of a face zone, a mouth band or a chin band?"""
    return any(inter(box, z) >= min(FACE_HIT * area(z), BOX_ON_FACE * area(box))
               for z in zones) or \
        any(inter(box, m) >= MOUTH_HIT * area(m) for m in mouths) or \
        any(inter(box, c) >= CHIN_HIT * area(c) for c in chins)


def assess(box, track):
    """How a graphic box meets the faces: {'hit': bool, 'mouth': bool,
    'when': (t0, t1) of the colliding seconds, 'face': union of the zones
    it hits} — hit when it covers FACE_HIT of a face zone or MOUTH_HIT of
    the mouth band (or lies BOX_ON_FACE inside a face zone) in HIT_SHARE of
    the seconds that show a face."""
    faced = hits = 0
    mouth = chin = False
    when, zs = [], []
    for t, faces in track:
        if not faces:
            continue
        faced += 1
        hit = False
        for f in faces:
            fz, mz, cz = face_zone(f), mouth_zone(f), chin_zone(f)
            a = inter(box, fz) / max(1e-9, area(fz))
            m = inter(box, mz) / max(1e-9, area(mz))
            c = inter(box, cz) / max(1e-9, area(cz))
            if a >= FACE_HIT or m >= MOUTH_HIT or c >= CHIN_HIT or \
                    inter(box, fz) >= BOX_ON_FACE * max(1e-9, area(box)):
                hit = True
                mouth = mouth or m >= MOUTH_HIT
                chin = chin or c >= CHIN_HIT
                zs.append(fz)
        if hit:
            hits += 1
            when.append(t)
    if faced > 2:
        collide = hits >= max(2, HIT_SHARE * faced)
    else:
        collide = hits > 0
    return {"hit": bool(collide), "mouth": bool(collide and mouth),
            "chin": bool(collide and chin and not mouth),
            "when": (min(when), max(when)) if when else None,
            "face": union(zs) if zs else None}


def clear_of_faces(box, zones):
    g = grow(box, CLEARANCE)
    return all(inter(g, z) <= 0.01 * area(z) for z in zones)


# ── a lane without a browser ──────────────────────────────────────────────
# The agent/MCP/shorts lanes ship no Chromium, so the write-time probe cannot
# run there. The keep-out still checks the face against the template's
# NOMINAL ink: its example measured by the probe at y = 0.5 (x0, top offset
# from y, x1, bottom offset), scaled by the item's size and moved by its
# x/y. It is an estimate — the reply says so. Widths depend on the copy, so
# the safe area is acted on only for COLUMN_TEMPLATES (width = their knob).
NOMINAL_INK = {
    "bar_compare": (0.056, -0.208, 0.944, 0.208),
    # Wave 3: the frosted card's ink at its example (value, title, body;
    # probed)
    "glass_card": (0.374, -0.042, 0.519, 0.04),
    "chapter_title": (0.115, -0.133, 0.93, 0.133),
    "chat_bubbles": (0.085, -0.3, 0.904, 0.015),
    "checklist": (0.237, -0.096, 0.756, 0.102),
    "comment_cta": (0.067, -0.156, 0.933, 0.162),
    # the cover's estimate follows its title (cover.layout, _cover_ink); this
    # row is the example's two lines at y 0.5
    "cover_headline": (0.14, -0.048, 0.86, 0.048),
    "counter": (0.081, -0.075, 0.933, 0.088),
    # midpoint of Apple Color Emoji (macOS: .548,-.058,.848,.081) and Noto
    # Color Emoji (the Linux render lanes: .511,-.088,.885,.110) glyph boxes
    "emoji_pop": (0.5295, -0.073, 0.8665, 0.0955),
    "follow_cta": (0.063, -0.056, 0.937, 0.054),
    "glow_title": (0.085, -0.119, 0.919, 0.121),
    # the persistent headline's estimate is its BAND (_headline_ink)
    "headline": (0.08, -0.075, 0.92, 0.075),
    "hook_title": (0.07, -0.056, 0.937, 0.069),
    "image_card": (0.104, -0.179, 0.907, 0.171),
    "line_chart": (0.056, -0.229, 0.944, 0.229),
    # the list's estimate follows its copy (_list_build_ink); this row is the
    # example's three items under a lead at y 0.5
    "list_build": (0.2, -0.13, 0.8, 0.13),
    "lower_third": (0.067, -0.044, 0.722, 0.044),
    "marker_text": (0.07, -0.052, 0.937, 0.06),
    "notification": (0.056, -0.173, 0.944, 0.069),
    "photo_stack": (0.059, -0.16, 0.941, 0.229),
    "phrase_build": (0.093, -0.125, 0.907, 0.127),
    "post_card": (0.081, -0.154, 0.926, 0.154),
    "progress_ring": (0.215, -0.162, 0.789, 0.194),
    "quote_card": (0.141, -0.175, 0.856, 0.15),
    "save_cta": (0.204, -0.048, 0.796, 0.046),
    "search_bar": (0.085, -0.04, 0.919, 0.281),
    "stat_card": (0.078, -0.158, 0.922, 0.156),
    "text_scramble": (0.085, -0.023, 0.911, 0.027),
    "timeline_steps": (0.096, -0.11, 0.889, 0.113),
    "typewriter": (0.178, -0.056, 0.83, 0.056),
    "versus_split": (0.126, -0.042, 0.852, 0.069),
    "word_slam": (0.081, -0.077, 0.922, 0.079),
}


# P2 knobs (Oct 2026) the browserless estimate must follow, never undercut:
# image_card keeps its card 60 design px (of 1080) inside the frame's sides
# (image_card.html), so an x near an edge stops there and so does its ink;
# timeline_steps' size is a LAYOUT width (timeline_steps.html): a narrower
# column wraps its notes and, at 4+ stops, stacks them in a column — taller,
# never a scaled-down box (measured: 4 stops with notes at size 0.75 stand
# 0.40 of the frame, against 0.17 at full width).
# glow_title's size above 1 lifts only its height cap: the title never runs
# past the width its example already fills, so the box does not grow with it.
SIDE_CLAMP = {"image_card": 60.0 / 1080 - 0.006}
LAYOUT_WIDTH = frozenset(("timeline_steps",))
WIDTH_BOUND = frozenset(("glow_title",))


def _clamp_sides(box, m):
    x0, y0, x1, y1 = box
    if x1 - x0 >= 1.0 - 2 * m:
        return shift(box, 0.5 - (x0 + x1) / 2.0, 0.0)
    if x0 < m:
        return shift(box, m - x0, 0.0)
    if x1 > 1.0 - m:
        return shift(box, (1.0 - m) - x1, 0.0)
    return box


def _layout_width_ink(params, row, k, dx, y, frame):
    """timeline_steps narrowed by its size knob (k < 1): the width follows
    k; the height grows as the notes wrap (~1/sqrt(k)), and a portrait row
    of 4+ stops goes vertical (the template's readable-floor rule) at about
    a tenth of the frame per stop, kept inside the template's safe band."""
    x0, top, x1, bottom = row
    rows = [r for r in (params.get("rows") or []) if isinstance(r, dict)]
    n = len(rows)
    notes = any(str(r.get("sub") or "").strip() for r in rows)
    titled = bool(str(params.get("title") or "").strip())
    port = frame is None or portrait(*frame)
    y_lo, y_hi = (0.08, 0.80) if port else (0.06, 0.94)
    if port and n >= 4 and (notes or n >= 5 or k <= 0.6):
        h = 0.08 + 0.1 * n + (0.07 if titled else 0.0)
    else:
        h = (bottom - top) / k ** 0.5
    h = min(h, y_hi - y_lo)
    cy = y + (top + bottom) / 2.0
    y0 = min(y_hi - h, max(y_lo, cy - h / 2.0))
    return (0.5 + dx - (0.5 - x0) * k, y0, 0.5 + dx + (x1 - 0.5) * k, y0 + h)


def nominal_ink(template, spec, params, frame=None):
    """The estimated ink box of a library template at these params, or None.
    ``frame`` = (W, H) lets the box follow a template's own clamp into the
    9:16 safe band (the counter and the lower third keep y 0.08-0.80)."""
    row = NOMINAL_INK.get(template)
    pspec = (spec or {}).get("params") or {}
    if not row or (pspec.get("y") or {}).get("type") != "float":
        return None
    example = (spec or {}).get("example") or {}
    k = 1.0
    for key in ("size", "scale", "width"):
        sp = pspec.get(key) or {}
        if sp.get("type") == "float":
            ref = num(example, key, sp.get("default", sp.get("max", 1.0)))
            k = num(params, key, ref) / max(ref, 1e-6)
            break
    xs = pspec.get("x") or {}
    dx = (num(params, "x", 0.5) - num(example, "x", xs.get("default", 0.5))) \
        if xs.get("type") == "float" else 0.0
    y = num(params, "y", pspec["y"].get("default", 0.5))
    if template == "headline":
        return _headline_ink(params or {}, y)
    if template == "cover_headline":
        import cover
        return cover.nominal_ink(dict(params or {}, y=y), frame)
    if template == "typewriter":
        return _typewriter_ink(params or {}, y, frame)
    if template == "list_build":
        return _list_build_ink(params or {}, y, frame)
    if template == "word_slam" and (params or {}).get("tier") == "hook":
        return _hook_ink(params or {}, y, frame)
    if template == "word_slam" and (params or {}).get("tier") == "payoff" \
            and str((params or {}).get("text") or "").strip():
        return _payoff_ink(params or {}, y, frame)
    if template == "word_slam" and (params or {}).get("tier") in TIER_INK:
        x0, top, x1, bottom = TIER_INK[params["tier"]]
        kw = min(1.0, k) if params["tier"] == "hero" else k
        return (0.5 + dx - (0.5 - x0) * kw, y + top * kw, 0.5 + dx + (x1 - 0.5) * kw,
                y + bottom * kw)
    if template in ("lower_third", "counter"):
        box = (_lower_third_ink if template == "lower_third" else _counter_ink)(params or {}, y, k)
        if frame and portrait(*frame) and box[3] - box[1] <= CLAMP_BAND[1] - CLAMP_BAND[0]:
            dy = max(0.0, CLAMP_BAND[0] - box[1]) - max(0.0, box[3] - CLAMP_BAND[1])
            box = shift(box, 0.0, dy)
        return box
    if template in LAYOUT_WIDTH and k < 1.0:
        return _layout_width_ink(params or {}, row, k, dx, y, frame)
    if template in WIDTH_BOUND:
        k = min(k, 1.0)
    x0, top, x1, bottom = row
    box = (0.5 + dx - (0.5 - x0) * k, y + top * k, 0.5 + dx + (x1 - 0.5) * k, y + bottom * k)
    if template in SIDE_CLAMP:
        box = _clamp_sides(box, SIDE_CLAMP[template])
    return box


# word_slam's tiers (round 4): the hero word fills ~94% of the width (at
# width 0.85; narrower with it) at up to 30% of the frame height (a short word; a long one is width-bound, so
# this is its tallest); the payoff lockup is a justified number over its
# noun (the Thiel '140 / CHARACTERS' at width 0.85: ~0.33 of the height).
TIER_INK = {"hero": (0.03, -0.15, 0.97, 0.15), "payoff": (0.075, -0.165, 0.925, 0.165)}

# Type metrics for the copy-sized estimates below (caps, tracking included,
# in font sizes per character; line height in font sizes), measured on the
# bundled fonts. An estimate: the probe measures the real box wherever a
# browser runs, and the renderer before it burns captions.
EM_PER_CHAR = {"condensed": 0.42, "grotesk": 0.61, "serif": 0.47, "script": 0.64}
LINE_H = {"condensed": 0.92, "grotesk": 0.88, "serif": 0.94, "script": 1.05}
CAP_RATIO = 0.72


def _words_of(text):
    return [w for w in str(text or "").replace("*", "").split() if w]


def _chars(words):
    return max(1, len(" ".join(words)))


# The hook tier (word_slam.html hookLayout): the rows holding a *starred*
# word are the main line, broken onto the fewest lines (up to 3) that set
# its caps at HOOK_CAP of the frame height (lines at most HOOK_LINE, the main
# block at most HOOK_MAIN); the other rows are a small lead-in.
HOOK_CAP, HOOK_LINE, HOOK_MAIN = 0.07, 0.11, 0.2


def hook_layout(params, aspect=9 / 16.0):
    """(main font size, main line count, lead font size, lead row count,
    widest line as a share of the width) of a hook-tier word_slam, as
    shares of the frame height — the template's hookLayout, estimated."""
    role = str(params.get("role") or "grotesk")
    em, lh = EM_PER_CHAR.get(role, 0.64), LINE_H.get(role, 0.88)
    width = num(params, "width", 0.85) or 0.85
    rows = [r for r in (ln.strip() for ln in str(params.get("text") or "").replace("\n", " / ")
                        .split("/")) if r]
    if not rows:
        return 0.0, 0, 0.0, 0, 0.0
    main_idx = [i for i, r in enumerate(rows) if "*" in r] or [len(rows) - 1]
    a, b = main_idx[0], main_idx[-1]
    main = rows[a:b + 1]
    lead = rows[:a] + rows[b + 1:]

    def size(group):
        widest = max(_chars(g) for g in group)
        return min(width * aspect / (widest * em), HOOK_LINE, HOOK_MAIN / (len(group) * lh))
    if len(main) == 1:
        ws = _words_of(main[0])
        cands = [[ws]] + [[ws[:i], ws[i:]] for i in range(1, len(ws))] + \
            [[ws[:i], ws[i:j], ws[j:]] for i in range(1, len(ws)) for j in range(i + 1, len(ws))]
    else:
        cands = [[_words_of(r) for r in main]]
    cands = [c for c in cands if all(c)]
    want = HOOK_CAP / CAP_RATIO
    scored = [(c, size(c)) for c in cands]
    ok = sorted((x for x in scored if x[1] >= want - 1e-4), key=lambda x: (len(x[0]), -x[1]))
    pick = ok[0] if ok else max(scored, key=lambda x: x[1] / 1.1 ** (len(x[0]) - 1))
    fs = pick[1]
    lead_fs = min(max(0.4 * fs, 0.035), 0.05)
    widest = max([_chars(g) * em * fs / aspect for g in pick[0]]
                 + [min(width, _chars(_words_of(r)) * em * lead_fs / aspect) for r in lead])
    return fs, len(pick[0]), lead_fs, len(lead), min(width, widest)


def _hook_ink(params, y, frame=None):
    W, H = frame or (1080, 1920)
    aspect = W / float(H)
    role = str(params.get("role") or "grotesk")
    lh = LINE_H.get(role, 0.88)
    fs, n, lead_fs, n_lead, w = hook_layout(params, aspect)
    kick = 0.045 if str(params.get("kicker") or "").strip() else 0.0
    h = n * fs * lh + n_lead * lead_fs * lh + kick
    # the ink: the glyphs and their contact shadow
    pad_y, pad_x = 0.1 * fs, 0.1 * fs / aspect
    top = min(max(y - h / 2.0, 0.06), 0.86 - h)
    x = num(params, "x", 0.5)
    return (max(0.0, x - w / 2.0 - pad_x), max(0.0, top - pad_y),
            min(1.0, x + w / 2.0 + pad_x), min(1.0, top + h + pad_y))


# The payoff tier (word_slam.html layout): the copy's lines fitted to the
# width inside the height budget (a single row of 2+ words stacks when that
# sets it clearly bigger), every line of a stack justified to the width at
# most PAYOFF_LINE of the frame height, the stack inside PAYOFF_STACK. The
# fixed tier box this replaces (y +-0.165 whatever the copy) read a one-word
# payoff five times taller than it draws: Earnings 4562 '*TERAWATT*' at
# width 0.765 rendered a 6.3% cap (~0.1 of the height), was estimated
# 0.49-0.78, and the keep-out and the caption plan avoided a third of the
# frame for it.
SLAM_H1, SLAM_HN = 0.25, 0.32           # heightOf: one line, a stack
PAYOFF_LINE, PAYOFF_STACK = 0.26, 0.42


def payoff_layout(params, aspect=9 / 16.0):
    """([font size per line], widest line as a share of the width) of a
    payoff-tier word_slam, as shares of the frame height — estimated like
    the page lays it out."""
    role = str(params.get("role") or "grotesk")
    em, lh = EM_PER_CHAR.get(role, 0.61), LINE_H.get(role, 0.88)
    width = num(params, "width", 0.85) or 0.85
    rows = [_words_of(r) for r in str(params.get("text") or "")
            .replace("\n", " / ").split("/")]
    rows = [r for r in rows if r] or [["-"]]

    def fit(groups):
        widest = max(_chars(g) for g in groups)
        budget = (SLAM_H1 if len(groups) == 1 else SLAM_HN) / (len(groups) * lh)
        return min(width * aspect / (widest * em), budget)
    groups = rows
    if len(rows) == 1 and len(rows[0]) >= 2:
        ws = rows[0]
        cands = [[ws]] + [[ws[:i], ws[i:]] for i in range(1, len(ws))] + \
            [[ws[:i], ws[i:j], ws[j:]] for i in range(1, len(ws))
             for j in range(i + 1, len(ws))]
        groups = max(cands, key=lambda c: fit(c) / 1.3 ** (len(c) - 1))
    if len(groups) > 1:
        sz = [min(width * aspect / (_chars(g) * em), PAYOFF_LINE)
              for g in groups]
        tot = sum(sz) * lh
        if tot > PAYOFF_STACK:
            sz = [v * PAYOFF_STACK / tot for v in sz]
    else:
        sz = [fit(groups)]
    widest = max(_chars(g) * em * v / aspect for g, v in zip(groups, sz))
    return sz, min(width, widest)


def _payoff_ink(params, y, frame=None):
    W, H = frame or (1080, 1920)
    aspect = W / float(H)
    role = str(params.get("role") or "grotesk")
    lh = LINE_H.get(role, 0.88)
    sz, w = payoff_layout(params, aspect)
    fs = max(sz)
    kick = 0.0
    if str(params.get("kicker") or "").strip():
        kick = min(max(0.3 * fs, 0.024), 0.035) * 1.15 + 0.06 * fs
    h = sum(sz) * lh + kick
    # the ink: the glyphs and their contact shadow
    pad_y, pad_x = 0.1 * fs, 0.1 * fs / aspect
    top = min(max(y - h / 2.0, 0.06), 0.86 - h)
    x = num(params, "x", 0.5)
    return (max(0.0, x - w / 2.0 - pad_x), max(0.0, top - pad_y),
            min(1.0, x + w / 2.0 + pad_x), min(1.0, top + h + pad_y))


# The accumulating list (list_build.html): one shared size — the widest
# item fills the column, inside the height budget (lead included) and at
# most LIST_LINE of the frame height a line; a long item breaks onto two
# lines when that sets the list 15% bigger.
LIST_LINE, LIST_GAP = 0.085, 0.22
LIST_LEAD_K, LIST_LEAD_MIN = 0.55, 0.03   # the lead: ~0.55 of the item size, >= 3% FH


def _list_lead_h(params, fs):
    if not str(params.get("lead") or "").strip():
        return 0.0
    return max(LIST_LEAD_MIN, LIST_LEAD_K * fs)


def list_layout(params, aspect=9 / 16.0):
    """(font size as a share of the frame height, line count, widest line as
    a share of the width) of a list_build, estimated like the page."""
    role = str(params.get("role") or "condensed")
    em, lh = EM_PER_CHAR.get(role, 0.46), LINE_H.get(role, 0.92)
    col = min(max(0.3, num(params, "width", 0.8)), 1.0 - 120.0 / 1080.0)
    budget = max(0.12, min(0.5, num(params, "height", 0.36)))
    lead = bool(str(params.get("lead") or "").strip())
    items = [_words_of(r.get("text") if isinstance(r, dict) else r)
             for r in (params.get("rows") or [])[:6]]
    items = [[ws] for ws in items if ws] or [[["-"]]]

    def size(its):
        lines = sum(len(it) for it in its)
        widest = max(_chars(ln) for it in its for ln in it)
        tall = lines * lh + max(0, len(its) - 1) * LIST_GAP
        by_h = budget / tall
        if lead:
            by_h = (budget - LIST_LEAD_MIN) / tall
            if LIST_LEAD_K * by_h > LIST_LEAD_MIN:
                by_h = budget / (tall + LIST_LEAD_K)
        return min(col * aspect / (widest * em), by_h, LIST_LINE)
    s = size(items)
    for _ in range(len(items)):
        cand = sorted((i for i, it in enumerate(items) if len(it) == 1 and len(it[0]) > 1),
                      key=lambda i: -_chars(items[i][0]))
        if not cand:
            break
        i = cand[0]
        ws = items[i][0]
        k = min(range(1, len(ws)), key=lambda k: max(_chars(ws[:k]), _chars(ws[k:])))
        trial = items[:i] + [[ws[:k], ws[k:]]] + items[i + 1:]
        s2 = size(trial)
        if s2 < s * 1.15:
            break
        items, s = trial, s2
    lines = sum(len(it) for it in items)
    widest = max(_chars(ln) for it in items for ln in it) * em * s / aspect
    return s, lines, min(col, widest), len(items)


def _list_build_ink(params, y, frame=None):
    W, H = frame or (1080, 1920)
    aspect = W / float(H)
    role = str(params.get("role") or "condensed")
    lh = LINE_H.get(role, 0.92)
    fs, lines, w, n = list_layout(params, aspect)
    h = _list_lead_h(params, fs) + fs * (lines * lh + max(0, n - 1) * LIST_GAP)
    top = min(max(y - h / 2.0, 0.06), 0.86 - h)
    x = num(params, "x", 0.5)
    # the ink: the glyphs and their contact shadow (the scrim's soft falloff
    # is not ink)
    px, py = 0.15 * fs / aspect, 0.1 * fs
    if params.get("align") == "left":
        col = min(max(0.3, num(params, "width", 0.8)), 1.0 - 120.0 / 1080.0)
        x0 = x - col / 2.0
        return (max(0.0, x0 - px), max(0.0, top - py), min(1.0, x0 + w + px),
                min(1.0, top + h + py))
    return (max(0.0, x - w / 2.0 - px), max(0.0, top - py), min(1.0, x + w / 2.0 + px),
            min(1.0, top + h + py))


def _typewriter_ink(params, y, frame=None):
    """The typewriter is a band-wide hero (round 4): type at least 5% of the
    frame height broken into a column 0.76 of the width (inside the 9:16
    safe area), on a plate that spans the band; its height follows the
    copy's line count."""
    W, H = frame or (1080, 1920)
    mono = str(params.get("font") or "mono") == "mono"
    base = (58 if mono else 64) * num(params, "size", 1.0) * min(1.0, max(0.62, H / 1920 + 0.12))
    fs = max(0.05 * H, base)
    plate = params.get("plate", True) is not False
    pad_x, pad_y = (0.62 * fs, 0.42 * fs) if plate else (0.0, 0.0)
    col = min(0.76 * W, W - 120)
    per = max(4, int((col - 2 * pad_x) / ((0.6 if mono else 0.52) * fs)))
    text = str(params.get("text") or "").replace("*", "")
    lines = sum(max(1, -(-len(part.strip()) // per)) for part in text.split("\n") if part.strip()) or 1
    half = (lines * 1.3 * fs + 2 * pad_y) / 2.0 / H
    half_w = (col / 2.0 if plate else min(col / 2.0, len(text) * (0.6 if mono else 0.52) * fs / 2.0)) / W
    return (0.5 - half_w, y - half, 0.5 + half_w, y + half)


# The counter's box is set by its copy too: a short figure is drawn huge
# (capped by height), a long one fitted to the width, and a label adds a
# line under (or over) it — larger under a short figure. Probed at y 0.5,
# size 1 (heights): '3x' 0.162, '100%' 0.146, '$1.2B' 0.15, '62,000+' 0.113,
# '1,000,000 users' 0.075; with a label '3x' 0.256, '100%' 0.235, '$1.2B'
# 0.25, '62,000+' 0.163 (the example), a label that wraps under '40' 0.289.
# The example's 0.163 put the Jobs '40 / fonts on the screen' (0.256) clear
# of a face it covered. Both tags stay inside y 0.08-0.80 on a 9:16 frame.
CLAMP_BAND = (0.08, 0.80)
COUNTER_W = 0.852            # the safe width the figure is fitted to


def _counter_ink(params, y, k):
    n = len(str(params.get("value") or "").strip())
    label = str(params.get("label") or "").replace("*", "").strip()
    h = 0.162 if n <= 3 else 0.15 if n <= 5 else 0.115 if n <= 7 else 0.08
    w = min(COUNTER_W, 0.12 + 0.19 * n)
    if label:
        h += (0.09 if n <= 5 else 0.05) + (0.035 if len(label) > 30 else 0.0)
        w = max(w, min(0.75, 0.02 + 0.035 * len(label)))
    w, half = min(COUNTER_W, w * k), h * k / 2.0
    if params.get("align") == "left":
        return (0.056, y - half, 0.056 + w, y + half)
    return (0.5 - w / 2.0, y - half, 0.5 + w / 2.0, y + half)


def _headline_ink(params, y):
    """The persistent headline holds a BAND: its column (width, centred on x)
    by the band height it may fill, centred on y. The block it draws is
    centred inside it (the Jobs example, kicker + two lines: 0.437-0.569 at
    y 0.5 in the default 0.15 band), so the band is the honest estimate of
    what another graphic must not share."""
    w = num(params, "width", 0.84)
    h = num(params, "height", 0.15)
    x = num(params, "x", 0.5)
    top = y - h / 2.0
    if num(params, "kicker_y", 0.0) > 0 and str(params.get("kicker") or "").strip() \
            and str(params.get("align") or "center") != "left":
        # a kicker set aside, on its own line beside the corner mark (a
        # centred block only: headline.html stacks a left-aligned one)
        top = min(top, num(params, "kicker_y", 0.0) - 0.02)
    return (x - w / 2.0, top, x + w / 2.0, y + h / 2.0)


# The lower third is the graphic placed beside a face by design, and its box
# is set by its copy: it hangs off the left (or right) margin, a name alone
# is ONE line about as wide as the name, and a long role wraps to a second
# line. Probed at y 0.5: 'Joe Rogan' alone 0.04 tall x 0.37 wide; 'Peter
# Thiel / Co-founder, PayPal' 0.088 x 0.655; 'Elon Musk / on The Joe Rogan
# Experience' 0.12 x 0.61; a 46-character role 0.154. The example's box for
# every one of them moved name-only tags that sat beside the face and left
# wrapped ones on the chin.
LT_MARGIN, LT_WIDTH = 0.067, 0.655


def _lower_third_ink(params, y, k):
    name = str(params.get("name") or "")
    role = str(params.get("role") or "").strip()
    w = LT_WIDTH
    if not role:
        half, w = 0.021, min(w, 0.03 + 0.038 * len(name))
    elif len(role) > 44:
        half = 0.078
    elif len(role) > 22:
        half = 0.062
    else:
        half = 0.044
    w, half = min(1.0 - 2 * LT_MARGIN, w * k), half * k
    if params.get("side") == "right":
        return (1.0 - LT_MARGIN - w, y - half, 1.0 - LT_MARGIN, y + half)
    return (LT_MARGIN, y - half, LT_MARGIN + w, y + half)


# Templates whose widest line FILLS their own width knob (word_slam fits its
# type to ``width``, phrase_build its widest row to the column): their
# estimated width is the drawn width whatever the copy, so a lane without a
# browser can keep them out of the side margins and the button rail as well.
# Every other template sizes to its copy, and its safe area waits for a probe.
COLUMN_TEMPLATES = frozenset(("word_slam", "phrase_build", "list_build"))


# ── captions as obstacles ─────────────────────────────────────────────────

def caption_band(y):
    """The block a caption anchored at ``y`` occupies (caption_carry's
    geometry: the one caption placement pass)."""
    return (caption_carry.COLUMN[0], y - caption_carry.CAP_HALF_H,
            caption_carry.COLUMN[1], y + caption_carry.CAP_HALF_H)


def caption_room(ys, zones, W, H, grow=(0.0, 0.0)):
    """A test for a candidate INK box: True when the caption plan, seeing
    the cover box around it (``grow`` = how far the cover reaches above and
    below the ink), still finds a band clear of it and of the face ``zones``
    for every caption anchor in ``ys`` it touches — the captions MOVE beside
    it — and False when they would have to stay touching it or go mute
    (caption_carry.plan: 'kept' / 'room')."""
    safe = caption_carry.safe_range(W, H)

    def ok(nb):
        cover = (nb[0], nb[1] - grow[0], nb[2], nb[3] + grow[1])
        return all(not caption_carry.collides([cover], y)
                   or caption_carry.clear_band([cover], zones, safe, y) is not None
                   for y in ys)
    return ok


def caption_obstacle(y, grow=(0.0, 0.0)):
    """The band a graphic's INK box must stay out of for the caption plan
    to see no collision with a caption anchored at ``y``: the caption block
    padded by caption_carry.GRAPHIC_PAD, and by how far the graphic's COVER
    box (what the plan compares, stored as its footprint) reaches above and
    below its ink — ``grow`` = (above, below)."""
    pad = caption_carry.GRAPHIC_PAD
    return (caption_carry.COLUMN[0], y - caption_carry.CAP_HALF_H - pad - grow[1],
            caption_carry.COLUMN[1], y + caption_carry.CAP_HALF_H + pad + grow[0])


# ── the solver ────────────────────────────────────────────────────────────

def settled_box(rep, times, field="ink"):
    """A settled box from a probe report: the union of its per-time ``field``
    boxes ("ink": what hides a face, INK_ALPHA; "cover": what a caption must
    clear, COVER_ALPHA), leaving out samples inside the entrance
    (ENTRANCE_S) when at least two later ones exist. None when the field
    holds no box (nothing that dense: a soft glow has no ink). A report
    without the field (an older probe) falls back to "ink", then to the
    visible boxes."""
    for key in ((field, "ink") if field != "ink" else ("ink",)):
        if key not in rep:
            continue
        rows = rep.get(key)
        if not isinstance(rows, list):
            break
        if rows and len(rows) == len(times):
            rows = [(t, b) for t, b in zip(times, rows) if b]
            late = [b for t, b in rows if t >= ENTRANCE_S]
            return union(late if len(late) >= 2 else [b for _t, b in rows])
        return union([b for b in rows if b])
    return union(rep.get("bboxes") or [])


def settled_ink(rep, times):
    """The graphic's settled INK box (what the face keep-out compares)."""
    return settled_box(rep, times, "ink")


def cover_box(rep, times):
    """The settled COVER box: what the item stores for the captions."""
    return settled_box(rep, times, "cover")


def applicable(template, spec, layer):
    if layer == "behind_subject" or template in EXEMPT_TEMPLATES:
        return False
    return (spec or {}).get("category") not in EXEMPT_CATEGORIES


def num(p, key, default):
    try:
        return float(p.get(key, default))
    except (TypeError, ValueError):
        return default


def patch_cost(patch, params, spec):
    """The horizontal part of a placement's cost: x travel, a size step,
    another align/side (y travel is added by the search)."""
    pspec = (spec or {}).get("params") or {}
    c = 0.0
    for k, v in patch.items():
        sp = pspec.get(k) or {}
        if k == "x":
            c += 0.5 * abs(float(v) - num(params, "x", sp.get("default", 0.5)))
        elif k in ("width", "size", "scale"):
            cur = num(params, k, sp.get("default", sp.get("max", 1.0)))
            c += SHRINK_COST * max(0.0, 1.0 - float(v) / max(cur, 1e-6))
        elif k in HORIZONTAL_KEYS:
            c += 0.08
    return c


def candidates(template, spec, params, box, variants, zones, W, H,
               captions=(), predict=True, mouths=(), clear_penalty=CLEAR_PENALTY,
               near_captions=(), room=None,
               require_clear=False, scene=(), chins=(), mark=None,
               pin_size=False, obstacles=()):
    """Ranked placements [(cost, patch, predicted box)] off every face (no real
    share of a zone or mouth band, on_face; grazing a zone's CLEARANCE costs
    CLEAR_PENALTY) and inside the safe area. ``variants`` are measured alternatives at the
    current y: [(patch, box)] (another align/side value, or a placement a
    first verification round rendered). Moves use the template's own ``y``
    (a box moves 1:1 with it), ``x`` and those enums, plus a size/width step
    when the graphic is too wide for the safe area. predict=False searches
    only y over the measured variants (no predicted x/size boxes). A move
    OFF a face pays ``clear_penalty`` for a spot that grazes a zone; a
    safe-area fix passes 0 (the design already sat that close).
    ``require_clear`` keeps only spots a full CLEARANCE off every zone (an
    ESTIMATED box, whose real ink can run a wrapped line taller than the
    template's example: a graze on the estimate is a collision on screen).
    ``room`` (caption_room): a spot touching a caption pays
    CAPTION_NO_ROOM_PENALTY on top when the caption plan would find no band
    clear of it and the face — the captions would stay on it or go mute — so
    a smaller graphic that leaves them a band wins (the Thiel counter under
    the chin, Oct 2026). ``scene``: scene-text boxes (a soft keep-out: up to
    SCENE_PENALTY by the share of the spot they cover). ``obstacles`` are
    visible reading regions that must remain clear, not a soft preference."""
    pspec = (spec or {}).get("params") or {}
    port = portrait(W, H)
    y_lo, y_hi = (SAFE_Y0, SAFE_Y1) if port else (0.02, 0.98)
    horiz = ([({}, tuple(box), 0.0)] if box else []) + \
        [(dict(p), tuple(b), patch_cost(p, params, spec)) for p, b in variants if b]
    sizer = next((k for k in ("width", "size", "scale")
                  if (pspec.get(k) or {}).get("type") == "float"), None)
    if template in LAYOUT_WIDTH:
        sizer = None        # a narrower layout is taller, not a smaller box
    if sizer and predict and not pin_size:
        # an unset size knob reads as its maximum (word_slam's width: 0.85)
        sp = pspec[sizer]
        cur = num(params, sizer, sp.get("default", sp.get("max", 1.0)))
        if template in WIDTH_BOUND:
            cur = min(cur, 1.0)     # its box is the size-1 box above 1
        lo = float(sp.get("min", 0.0))
        for p, b, c in list(horiz):
            cx = (b[0] + b[2]) / 2.0
            fits = []
            if port and {"side", "rail"} & set(safe_issues((b[0], 0.6, b[2], 0.7), W, H)):
                # the exact steps that bring the width inside the margins / rail
                fits = [min((RAIL_X1 - cx) / max(1e-6, b[2] - cx), (cx - SAFE_X0) / max(1e-6, cx - b[0])),
                        min((SAFE_X1 - cx) / max(1e-6, b[2] - cx), (cx - SAFE_X0) / max(1e-6, cx - b[0]))]
            for f in sorted({round(v - 0.005, 3) for v in fits} | set(SHRINK_STEPS)):
                if f >= 1.0 or f < 0.75 or cur * f < lo:
                    continue
                horiz.append((dict(p, **{sizer: round(cur * f, 3)}), scale_about(b, f),
                              c + SHRINK_COST * (1 - f)))
    xs = pspec.get("x") if (pspec.get("x") or {}).get("type") == "float" else None
    if xs and predict:
        xcur = num(params, "x", xs.get("default", 0.5))
        steps = sorted({round(0.01 * k, 2) for k in range(-10, 11)} |
                       {round(0.02 * k, 2) for k in range(-20, 21)})
        for p, b, c in list(horiz):
            for d in steps:
                nx = round(xcur + d, 3)
                if not d or not float(xs.get("min", 0)) <= nx <= float(xs.get("max", 1)):
                    continue
                nb = shift(b, d, 0.0)
                if nb[0] < -EDGE_TOL or nb[2] > 1 + EDGE_TOL:
                    continue
                if template in SIDE_CLAMP and _clamp_sides(nb, SIDE_CLAMP[template]) != nb:
                    continue        # the template stops it short of there
                horiz.append((dict(p, x=nx), nb, c + 0.5 * abs(d)))
    ys = pspec.get("y") if (pspec.get("y") or {}).get("type") == "float" else None
    ycur = num(params, "y", (ys or {}).get("default", 0.5)) if ys else None
    if ys:
        lo, hi = float(ys.get("min", 0.0)), float(ys.get("max", 1.0))
        heights = [round(lo + 0.005 * i, 3) for i in range(int(round((hi - lo) / 0.005)) + 1)]
    else:
        heights = [None]
    out = []
    for p, b, c in horiz:
        for ny in heights:
            dy = (ny - ycur) if ny is not None else 0.0
            nb = shift(b, 0.0, dy)
            if nb[1] < y_lo - EDGE_TOL or nb[3] > y_hi + EDGE_TOL or nb[0] < -EDGE_TOL \
                    or nb[2] > 1 + EDGE_TOL:
                continue
            if safe_issues(nb, W, H) or on_face(nb, zones, mouths, chins):
                continue
            if any(inter(nb, z) > 1e-6 for z in obstacles):
                continue
            if mark is not None and on_mark(nb, mark):
                continue
            cost = c + abs(dy)
            if (clear_penalty or require_clear) and not clear_of_faces(nb, zones):
                if require_clear:
                    continue
                cost += clear_penalty
            on_block = any(inter(nb, cb) > 0 for cb in captions)
            if on_block:
                cost += CAPTION_PENALTY
            elif any(inter(nb, cb) > 0 for cb in near_captions):
                cost += CAPTION_NEAR_PENALTY
            else:
                on_block = None             # clear of every caption
            if on_block is not None and room is not None and not room(nb):
                cost += CAPTION_NO_ROOM_PENALTY
            if scene:
                cost += SCENE_PENALTY * min(1.0, sum(inter(nb, sb) for sb in scene)
                                            / max(1e-9, area(nb)))
            patch = dict(p)
            if ny is not None and abs(dy) > 1e-9:
                patch["y"] = ny
            out.append((round(cost, 4), patch, nb))
    out.sort(key=lambda r: (r[0], json.dumps(r[1], sort_keys=True)))
    return out


def distinct(cands, k=6):
    """The k cheapest candidates that differ in their knobs (another value of
    x/size/align/side) or land more than 0.03 apart in y — verification
    samples alternatives, not neighbours."""
    def knobs(c):
        return {key: v for key, v in c[1].items() if key != "y"}

    def same(a, b):
        ka, kb = knobs(a), knobs(b)
        if set(ka) != set(kb):
            return False
        for key in ka:
            va, vb = ka[key], kb[key]
            if isinstance(va, (int, float)) and isinstance(vb, (int, float)):
                if abs(float(va) - float(vb)) >= 0.015:
                    return False
            elif va != vb:
                return False
        return abs(a[2][1] - b[2][1]) < 0.03
    picked = []
    for c in cands:
        if any(same(c, p) for p in picked):
            continue
        picked.append(c)
        if len(picked) == k:
            break
    return picked


def where_label(box, zones):
    """'above the head' / 'below the chin' / 'beside the face' / ''."""
    if not zones:
        return ""
    top = min(z[1] for z in zones)
    bottom = max(z[3] for z in zones)
    # A clear spot may still graze the zones' outer fifth (a push-in grows
    # the chin zone for part of the window; on_face tolerates a sliver), and
    # that is still the band under the chin, not a spot beside the face.
    edge = max(0.01, 0.2 * (bottom - top))
    if box[3] <= top + edge:
        return "above the head"
    if box[1] >= bottom - edge:
        return "below the chin"
    return "beside the face"
