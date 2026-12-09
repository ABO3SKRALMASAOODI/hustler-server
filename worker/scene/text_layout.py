"""Seat the final composed words after palette expansion, on their rendered ink."""

from collections import defaultdict
from itertools import groupby
import math

import numpy as np

from .palette.kit import MARK, backplate_box, item_box, metrics
from .motion import Cam
from .plan import A, AR
from .runtime import plane_hom


def shared_source_credits(views):
    """One continuous publisher credit across adjacent views of the same cited event."""
    runs = []
    for _, group in groupby(views, key=lambda view: (view[2], view[3])):
        run = []
        for view in group:
            if not run or run[-1][1] != view[0]:
                run = []
                runs.append(run)
            run.append(view)
    credits = []
    for run in runs:
        if len(run) > 1:
            events = {view[4] for view in run if view[4]}
            label = events.pop() if len(events) == 1 else run[0][3]
            credits.append((run[0][0], run[-1][1], label))
    return credits


def proof_bounds(card, frame, width, height):
    """The projected evidence page, or its cited line when the camera fills the phone."""
    at = card["f"][0]
    x, y, scale, rot, rx, ry = (A(card.get(k, v), frame, at)
                                 for k, v in (("x", .5), ("y", .5), ("s", 1), ("rot", 0), ("rx", 0), ("ry", 0)))
    transform = plane_hom(x*width, y*height, scale, math.radians(rot), rx, ry, width, height, card.get("persp", 1.2))
    def project(box):
        l, t, r, b = box
        corners = np.array([[(u-.5)*card["w"]*width, (v-.5)*card["h"]*height, 1]
                            for u, v in ((l,t), (r,t), (l,b), (r,b))]) @ transform.T
        xy = corners[:, :2] / np.maximum(corners[:, 2:], 1e-6) / [width, height]
        return (*xy.min(axis=0), *xy.max(axis=0))
    page = project([0, 0, 1, 1])
    return project(card["proof_line"]) if card.get("proof_line") and page[3] - page[1] > .74 else page


FOLLOW_S = 0.35            # the head the crop follows is the track averaged this far either side (detector jitter, not motion)


def smooth_track(track, half_s=FOLLOW_S):
    """The tracked head boxes [[t, x0, y0, x1, y1]] averaged over a window of +-half_s seconds: a camera operator
    follows the head's motion, not the face detector's frame-to-frame jitter (a 0.01 wobble of a 1920 source is
    34 output pixels at a portrait crop's scale)."""
    rows = [list(map(float, r[:5])) for r in track or [] if len(r) >= 5]
    if len(rows) < 3:
        return rows
    out = []
    for t, *_ in rows:
        near = [r for r in rows if abs(r[0] - t) <= half_s]
        out.append([t] + [sum(r[k] for r in near) / len(near) for k in range(1, 5)])
    return out


def _track_at(track, times, t):
    from bisect import bisect_left
    j = min(bisect_left(times, t), len(track) - 1)
    prev = max(0, j - 1)
    u = min(1, max(0, (t - times[prev]) / max(1e-6, times[j] - times[prev])))
    return [v + (w - v) * u for v, w in zip(track[prev][1:], track[j][1:])]


def clear_of_marks(cam, crop, head, marks, pad=0.006):
    """Move, else tighten, a crop so it shows none of the source's own marks (a corner bug, a sponsor's mark, a burned-in
    lower third: boxes [x0, y0, x1, y1] in picture fractions, measured on the take), keeping the head (x0, y0, x1, y1)
    inside. A sideways move is tried first, the smaller one that keeps the head; else the crop's edge is drawn in above
    (or below) the mark, as tight as the pixels allow. Returns the crop."""
    l, top, right, bot = crop
    hx0, hy0, hx1, hy1 = head
    for _ in range(4):
        hit = [m for m in marks if m[0] < right and l < m[2] and m[1] < bot and top < m[3]]
        if not hit:
            break
        ax0, ay0, ax1, ay1 = hit[0]
        w = right - l
        moves = []
        to_right = ax1 + pad                            # the crop's left edge just past the mark
        if to_right + w <= 1.0 and to_right <= hx0 and hx1 <= to_right + w:
            moves.append(to_right - l)
        to_left = ax0 - pad                             # or its right edge just before it
        if to_left - w >= 0.0 and to_left - w <= hx0 and hx1 <= to_left:
            moves.append(to_left - right)
        others = [m for m in marks if m is not hit[0]]
        moves = sorted(moves, key=lambda dx: (any(m[0] < right + dx and l + dx < m[2] and m[1] < bot and top < m[3]
                                                  for m in others), abs(dx)))
        if moves:
            l, right = l + moves[0], right + moves[0]
            continue
        # no sideways room: draw the crop's edge nearest the mark in past it, on the head, as tight as the pixels allow
        below = (ay0 + ay1) / 2 >= (top + bot) / 2
        h = max((ay0 - pad - top) if below else (bot - ay1 - pad), 1e-3)
        w2 = max(h * cam.aspect * cam.ph / cam.pw, cam.w_min)
        if w2 >= w - 1e-6:
            break                                       # nothing tighter is possible: the mark stays (never the head)
        h2 = cam.h_of(w2)
        tight = cam.rect((hx0 + hx1) / 2, top + h2 / 2 if below else bot - h2 / 2, w2)
        if not (tight[0] <= hx0 and hx1 <= tight[2] and tight[1] <= hy0 and hy1 <= tight[3]):
            break                                       # tighter would cut the head: the mark stays, never the head
        l, top, right, bot = tight
    return [l, top, right, bot]


def speaker_seats(scene, metadata):
    """Keep the active tracked face inside the final animated crop, including device moves.

    A take's crop follows the head: the driver framed it on the take's reference face, and every frame the crop moves
    by how far the (smoothed) tracked head has moved from that reference, so the speaker fills the portrait frame
    while he leans and turns (coherence round 4: a moving head was shown as a 16:9 window on dark for 19 s). The crop
    stays clear of the source's own marks (meta "marks": its corner bugs and burned-in labels). A card showing a take
    (a fitted source frame) keeps its own crop, but its face is still a seat the captions keep off."""
    seats = {}
    width, height = scene["frame"]
    for shot in scene["items"]:
        meta = metadata.get(shot.get("pic"))
        panel = shot.get("speaker_panel")
        framed = shot["k"] == "card" and shot.get("source_frame") and not panel
        if (shot["k"] != "shot" and not panel and not framed) or not meta or not meta.get("faces"):
            continue
        lo, hi = shot["f"]
        if hi <= lo:
            continue
        w, h = (shot["w"], shot["h"]) if (panel or framed) else (1., 1.)
        cam = Cam(meta["pw"], meta["ph"], width*w/(height*h), width*w, meta.get("max_up", 3))
        track = smooth_track(meta.get("track") or [])
        times = [row[0] for row in track]
        fx, fy, fw, fh = max(meta["faces"], key=lambda r:r[2]*r[3])[:4]
        marks = [list(map(float, m[:4])) for m in meta.get("marks") or [] if len(m) >= 4]
        crops, heads = [], []
        for f in range(lo, hi):
            if track:
                a, b = shot.get("src", [lo/scene["fps"], hi/scene["fps"]])
                t = a + (b-a)*(f-lo)/(hi-lo)
                x,y,r,bottom = _track_at(track, times, t)
            else:
                x,y,r,bottom = fx,fy,fx+fw,fy+fh
            crop = shot.get("crop") or [0,0,1,1]
            l,top,right,bot = crop[f-lo] if isinstance(crop[0],list) else crop
            if not framed:
                cx,cy = (x+r)/2,(y+bottom)/2
                if track and shot["k"] == "shot" and shot.get("crop"):
                    # follow: the framing keeps the head where the driver set it on the reference face
                    dx, dy = cx - (fx + fw/2), cy - (fy + fh/2)
                    l,top,right,bot = cam.rect((l+right)/2 + dx, (top+bot)/2 + dy, right-l)
                # Anchor even when a palette pan has already taken the head's centre outside the crop.
                if not (l<cx<right and top<cy<bot):
                    l,top,right,bot = cam.rect(cx,cy,right-l)
                l,top,right,bot = cam.keep_whole([l,top,right,bot],[(x,y,r-x,bottom-y)])
            crops.append([l,top,right,bot])
            heads.append((x,y,r,bottom))
        if marks and not framed:
            crops = clear_shot_of_marks(cam, crops, heads, marks)
        for f, (l,top,right,bot), (x,y,r,bottom) in zip(range(lo, hi), crops, heads):
            face = [(x-l)/(right-l),(y-top)/(bot-top),(r-l)/(right-l),(bottom-top)/(bot-top)]
            if panel or framed:
                scale = A(shot.get("s",1),f,lo)
                cx, cy = A(shot.get("x",.5),f,lo), A(shot.get("y",.5),f,lo)
                face = [cy+(q-.5)*h*scale if i%2 else cx+(q-.5)*w*scale for i,q in enumerate(face)]
            seats[f] = face
        if not framed:
            shot["crop"] = crops
    return seats


EASE_C = 0.012       # how far the crop's centre may travel in one frame while it clears a mark (picture fraction)
EASE_W = 0.006       # and how much its width may change


def _padded(head):
    """The head with keep_whole's hair above and chin below (FACE_MARGIN): a crop edge drawn in to clear a mark never
    slices the top of the head or the chin. Sideways the detector's box stands, so a bug beside the head can still be
    cleared."""
    from .motion import FACE_MARGIN
    x, y, r, b = head
    fh = b - y
    return (x, max(y - fh * (FACE_MARGIN + 0.18), 0.0), r, min(b + fh * FACE_MARGIN, 1.0))


def clear_shot_of_marks(cam, crops, heads, marks):
    """The source's marks cleared frame by frame, and the camera eased between those framings (round 5 review: a
    choice made per frame between a sideways move and a tighter crop jumped 0.13 wide and zoomed 11% inside one frame;
    one change for the whole shot let marks back into other frames). Each frame's target keeps the head whole and the
    marks out; the crop travels toward it at most EASE_C / EASE_W a frame, and jumps to it only when easing would cut
    the head."""
    targets = [clear_of_marks(cam, c, _padded(hd), marks) for c, hd in zip(crops, heads)]
    out, prev = [], None
    for t, hd in zip(targets, heads):
        if prev is None:
            cur = t
        else:
            def toward(a, b, lim):
                return a + max(-lim, min(lim, b - a))
            cx = toward((prev[0] + prev[2]) / 2, (t[0] + t[2]) / 2, EASE_C)
            cy = toward((prev[1] + prev[3]) / 2, (t[1] + t[3]) / 2, EASE_C)
            w = toward(prev[2] - prev[0], t[2] - t[0], EASE_W)
            cur = cam.rect(cx, cy, w)
            x, y, r, b = hd
            if not (cur[0] <= x and r <= cur[2] and cur[1] <= y and b <= cur[3]):
                cur = t                                 # the head first
        out.append(cur)
        prev = cur
    return out


def share_display_copy(items):
    """Give identical lettering one owner per frame across caption, display and palette layers."""
    used = defaultdict(dict)
    # A grouped device (a counter's steps, a typewriter's states, a reading card's rows) is one performance: its own
    # lettering is never hidden here, and an ungrouped display copy of the same text gives way to it on the frames
    # it shows (26 Nov: a counter and a display row of the same figure were both on screen). The caption keeps its
    # seat: the palette hands it off on the device's own clock.
    grouped = defaultdict(set)
    for it in items:
        if it.get("k") == "word" and it.get("t") and it.get("text_group"):
            lo, hi = it["f"]
            alpha = it.get("op", 1)
            grouped[" ".join(it["t"].split()).casefold()].update(
                f for f in range(max(lo, it.get("on", lo)), hi) if A(alpha, f, lo) > .01)
    words = [it for it in items if it.get("k") == "word" and it.get("t") and not it.get("text_group")]
    # The caption already belongs to its sentence. Retain it in that seat when a second
    # type device happens to request exactly the same word or figure.
    for it in sorted(words, key=lambda row: (row.get("role") != "cap", -row.get("z", 0))):
        text = " ".join(it["t"].split()).casefold()
        origin = it.get("v"), it.get("role")
        lo, hi = it["f"]
        alpha = it.get("op", 1)
        changed = None
        for f in range(max(lo, it.get("on",lo)), hi):
            if A(alpha,f,lo) <= .01:
                continue
            owner = used[text].setdefault(f, origin)
            if (owner != origin and not (owner[1] == origin[1] == "cap")) or (f in grouped[text] and origin[1] != "cap"):
                if changed is None:
                    changed = [A(alpha,q,lo) for q in range(lo,hi)]
                changed[f-lo] = 0
        if changed is not None:
            it["op"] = changed


def resolve(scene, speaker_layout=None):
    share_display_copy(scene["items"])
    width, height = scene["frame"]
    voices = scene["voices"]
    # Palette underlines are drawn on the measured glyphs before the final layout.
    # Preserve their position within the line through every later translation and scale.
    hosts = {it["id"]: it for it in scene["items"] if it["k"] == "word"}
    underlines = []
    for effect in scene["items"]:
        word = hosts.get(effect.get("underline_for"))
        if word:
            frames = range(*effect["f"])
            before = [item_box(word, voices, width, height, f) for f in frames]
            underlines.append((effect, word, frames, before))
    occupied = defaultdict(lambda: [MARK])
    faces = speaker_seats(scene, speaker_layout or {})
    for frame, face in faces.items():
        occupied[frame].append(face)
    for card in scene["items"]:
        if not card.get("inset_seat"):
            continue
        lo, hi = card["f"]
        if not any(f in faces for f in range(lo, hi)):
            continue
        # Keep the incoming tile in its own band until the cut hands it the screen.
        bottom = max(face[3] for f, face in faces.items() if lo <= f < hi)
        top = min(face[1] for f, face in faces.items() if lo <= f < hi)
        lower = .96-bottom > top-MARK[3]
        edge = bottom+.015 if lower else top-.015
        room = max(.01, .98-edge if lower else edge-MARK[3]-.01)
        scales = [min(A(card.get("s",1),f,lo),room/card["h"]) for f in range(lo,hi)]
        card.update(s=scales, y=[edge + (1 if lower else -1)*card["h"]*s/2 for s in scales])
        for f, scale in zip(range(lo,hi),scales):
            x,y = A(card["x"],f,lo), A(card["y"],f,lo)
            w,h = card["w"]*scale/2,card["h"]*scale/2
            occupied[f].append((x-w,y-h,x+w,y+h))
    # A speaker panel opened for a stack reserves the strip directly beneath
    # its live image. Follow the measured edge through the pullback and release.
    panel_edges = defaultdict(dict)
    for card in scene["items"]:
        if card.get("panel_type"):
            lo, hi = card["f"]
            panel_edges[card["panel_type"]].update({
                f: A(card["y"],f,lo) + card["h"]*A(card.get("s",1),f,lo)/2
                for f in range(lo,hi)
            })
    overflow = set()
    active = defaultdict(list)
    document_baselines = {}
    seated = speaker_layout or {}
    for layer in scene["items"]:
        if layer.get("source_ink") or layer.get("proof_line") or layer.get("source_frame"):
            lo, hi = layer["f"]
            # A fitted card of the speaker's own take is his picture, not a page: its face is the seat the words keep
            # off (speaker_seats), and the rest of the picture may carry them (round 4: the whole card was taken, so
            # the caption landed on his mouth wherever the layout found room).
            on_face = (layer.get("k") == "card" and layer.get("source_frame") and not layer.get("proof_line")
                       and (seated.get(layer.get("pic")) or {}).get("faces"))
            for f in range(lo, hi):
                if A(layer.get("op", 1), f, lo) > .01:
                    occupied[f].extend(layer.get("source_ink", []))
                    if "caption_baseline" in layer:
                        document_baselines[f] = layer["caption_baseline"]
                    if (layer.get("proof_line") or layer.get("source_frame")) and not (on_face and f in faces):
                        occupied[f].append(proof_bounds(layer, f, width, height))
    fixed = {f: list(boxes) for f,boxes in occupied.items()}
    # Choose the reading baseline for the continuous interview picture. Word
    # timings and horizontal positions still come from the original page.
    reading_seat = {}
    for _, run in groupby(enumerate(sorted(faces)), lambda pair: pair[1]-pair[0]):
        frames = [frame for _,frame in run]
        baseline = min(.91, max(.79, max(faces[f][3] for f in frames)+.045))
        reading_seat.update(dict.fromkeys(frames, baseline))

    # A caption may start on the face and finish on the source document. Carry
    # the whole page to the document's reading seat, including its earlier words.
    document_pages = {}
    if document_baselines:
        for token in scene["items"]:
            if token.get("role") == "cap" and "chunk" in token:
                seats = [document_baselines[f] for f in range(*token["f"]) if f in document_baselines]
                if seats:
                    chunk = token["chunk"]
                    document_pages[chunk] = max(document_pages.get(chunk, 0), max(seats))

    def ink_box(layer, f):
        measure = backplate_box if layer.get("backplate") else item_box
        return measure(layer, voices, width, height, f)

    words, groups = [], {}
    for layer in scene["items"]:
        glyph = layer["k"] == "join" and layer.get("mode") == "glyph"
        if not glyph and layer["k"] != "word":
            continue
        group = layer.get("text_group")
        caption = not glyph and layer.get("role") == "cap"
        if caption:
            layer["contrast_shadow"] = True
        if caption and "chunk" in layer:
            lo, hi = layer["f"]
            if layer["chunk"] in document_pages:
                layer["y"] = document_pages[layer["chunk"]]
            elif lo in reading_seat:
                layer["y"] = reading_seat[lo]
            group = ("caption", layer["chunk"])
        if caption and group is None:
            # The authored line types on word by word. All of its words leave on
            # the same frame and must share a translation, even across a cut.
            group = ("caption", layer["f"][1], layer.get("v"))
        if group is None and not glyph:
            words.append(layer)
            continue
        key = group or layer["id"]
        g = groups.setdefault(
            key, {"id": str(key), "role": "cap" if caption else "registered", "layers": [], "boxes": {}}
        )
        g["layers"].append(layer)
        if caption and "chunk" in layer and (layer["chunk"] in document_pages or layer["f"][0] in reading_seat):
            g["reading"] = True
        lo, hi = layer["f"]
        measure = (
            dict(layer, k="word", x=layer.get("x0", 0.5), y=layer.get("y0", 0.5))
            if glyph
            else layer
        )
        for f in range(lo, hi):
            if A(layer.get("a" if glyph else "op", 1), f, lo) <= 0.01:
                continue
            box = ink_box(measure, f)
            if box:
                old = g["boxes"].get(f, box)
                g["boxes"][f] = (
                    min(old[0], box[0]),
                    min(old[1], box[1]),
                    max(old[2], box[2]),
                    max(old[3], box[3]),
                )
    for g in groups.values():
        if g["boxes"]:
            g["f"] = [min(g["boxes"]), max(g["boxes"]) + 1]
            words.append(g)

    def frame_box(it, f):
        if "layers" not in it:
            return ink_box(it, f)
        box = it["boxes"].get(f)
        if box:
            lo = it["f"][0]
            dx, dy, scale = (
                A(it.get(k, v), f, lo) for k, v in (("x", 0), ("y", 0), ("s", 1))
            )
            return tuple(
                0.5 + (n - 0.5) * scale + (dy if i % 2 else dx)
                for i, n in enumerate(box)
            )

    # One constant translation over an item's life whenever possible. Earlier
    # words at the same priority keep their seat as the next word types on.
    words.sort(
        key=lambda it: (
            -2 if it.get("reading") else {"registered": -1, "cap": 0, "big": 2, "stat": 3}.get(it.get("role"), 1),
            it["f"][0],
            -it.get("z", 0),
            it["id"],
        )
    )
    for it in words:
        lo, hi = it["f"]
        boxes = {}
        display_on_take = it.get("role") == "big" and any(f in faces for f in range(lo, hi))
        if it.get("role") == "cap" and "layers" in it:
            # Fit the whole spoken page once, including accent overshoot and stroke.
            # A page crossing a picture cut keeps the same scale on both shots.
            extents = it["boxes"].values()
            left, right = min(b[0] for b in extents), max(b[2] for b in extents)
            if left < .03 or right > .97:
                scale = min(1., .94 / max(right-left, 1e-6))
                x = max(.03-(.5+(left-.5)*scale), min(0., .97-(.5+(right-.5)*scale)))
                centre_y = (min(b[1] for b in extents)+max(b[3] for b in extents))/2
                it.update(s=scale, x=x, y=(centre_y-.5)*(1-scale))
        if display_on_take:
            # Measure the moving ink, including the overshoot of a palette word.
            # Leave an editorial margin on both sides of a full-width headline.
            extents = [frame_box(it, f) for f in range(lo, hi)]
            widest = max((box[2] - box[0] for box in extents if box), default=0)
            if widest > .86:
                base = it.get("s", 1)
                it["s"] = [A(base, f, lo) * .86 / widest for f in range(lo, hi)]
        for f in range(lo, hi):
            if A(it.get("op", 1), f, lo) > 0.01:
                box = frame_box(it, f)
                if box:
                    boxes[f] = box
                    active[f].append(it)
        if not boxes:
            continue

        panel = panel_edges.get(it["id"], {})
        def available(frames):
            intervals = []
            low, high = -1.0, 1.0
            for f in frames:
                x0, y0, x1, y1 = boxes[f]
                top_margin = MARK[3] + .018 if display_on_take else .04
                top_margin = max(top_margin, panel.get(f, 0) + .008)
                low, high = max(low, top_margin - y0), min(high, .94 - y1)
                for left, top, right, bottom in occupied[f]:
                    if x0 < right and left < x1:
                        intervals.append((top - y1 - 0.006, bottom - y0 + 0.006))
            if low <= 0 <= high and not any(a < 0 < b for a, b in intervals):
                return 0.0
            candidates = {low, high}
            for a, b in intervals:
                candidates.update((a, b))
            return next(
                (
                    v
                    for v in sorted(candidates, key=abs)
                    if low <= v <= high and all(not a < v < b for a, b in intervals)
                ),
                None,
            )

        shift = available(boxes)
        if shift is None and it.get("role") == "registered":
            # Fit the complete moving lockup in one seat across its lifetime.
            # Scale about the centre of its ink, including the entrance overshoot.
            cx = (min(b[0] for b in boxes.values())+max(b[2] for b in boxes.values()))/2
            cy = (min(b[1] for b in boxes.values())+max(b[3] for b in boxes.values()))/2
            original = boxes
            for size in (.90, .80, .70, .60, .50):
                boxes = {f:tuple(c+(q-c)*size for q,c in zip(b,(cx,cy,cx,cy))) for f,b in original.items()}
                shift = available(boxes)
                if shift is not None:
                    it.update(s=size, x=(cx-.5)*(1-size), y=(cy-.5)*(1-size))
                    break
            else:
                boxes = original
        # A crowded moving composition can require a different seat on a cut.
        dy = {}
        for f, (x0, y0, x1, y1) in boxes.items():
            offset = shift if shift is not None else available([f])
            if offset is None:
                # A full-width stack fills the vertical area. Try a free column.
                for dx in sorted(
                    {
                        edge
                        for l, t, r, b in occupied[f]
                        for edge in (l - x1 - 0.006, r - x0 + 0.006)
                    },
                    key=abs,
                ):
                    if (
                        0.01 <= x0 + dx
                        and x1 + dx <= 0.99
                        and all(
                            x1 + dx <= l or r <= x0 + dx or y1 <= t or b <= y0
                            for l, t, r, b in occupied[f]
                        )
                    ):
                        if not isinstance(it.get("x"), list):
                            it["x"] = [it.get("x", 0)] * (hi - lo)
                        it["x"][f - lo] += dx
                        x0, x1 = x0 + dx, x1 + dx
                        break
                else:
                    overflow.add(f)
                offset = 0.0
            dy[f] = offset
            # Leave a line of breathing room around display lettering at phone size.
            margin = 0.027 if "layers" in it else 0.0
            occupied[f].append((x0, y0 + offset - margin, x1, y1 + offset + margin))
        if any(dy.values()):
            ys = [A(it.get("y", 0), f, lo) + dy.get(f, 0.0) for f in range(lo, hi)]
            it["y"] = ys[0] if min(ys) == max(ys) else ys
        it["contrast_shadow"] = it.get("role") in ("cap", "stat", "big")

    # When neither axis has room, stack the whole frame in priority order.
    # Preserve each word's motion at all other frames.
    for f in sorted(overflow):
        stack = active[f]
        # Make a column in the largest vertical band left by fixed faces, evidence and the mark.
        free = []
        top = .05
        for _, y0, _, y1 in sorted(fixed.get(f, [MARK]), key=lambda box: box[1]):
            if y0 > top:
                free.append((top, min(.94,y0-.006)))
            top = max(top,y1+.006)
        if top < .94:
            free.append((top,.94))
        begin,end = max(free, key=lambda r:r[1]-r[0], default=(.05,.94))
        slot = (end-begin) / len(stack)
        for row, it in enumerate(stack):
            x0, y0, x1, y1 = frame_box(it, f)
            scale = min(
                1.0, 0.93 * slot / max(y1 - y0, 1e-6), 0.94 / max(x1 - x0, 1e-6)
            )
            lo, hi = it["f"]
            cx, cy = (x0+x1)/2, (y0+y1)/2
            tx, ty = A(it.get("x",0),f,lo), A(it.get("y",0),f,lo)
            # A group's scale pivots at screen centre; a single sprite scales at its own ink centre.
            if "layers" in it:
                cx = .5+(cx-.5-tx)*scale+tx
                cy = .5+(cy-.5-ty)*scale+ty
            for key, val in (
                ("s", A(it.get("s", 1), f, lo) * scale),
                ("x", tx + .5 - cx),
                (
                    "y",
                    ty
                    + begin
                    + (row + 0.5) * slot
                    - cy,
                ),
            ):
                if not isinstance(it.get(key), list):
                    it[key] = [it.get(key, 1 if key == "s" else 0)] * (hi - lo)
                it[key][f - lo] = val

    # Move all layers of a stencil by the same transform. Separating the dark
    # cutout, bright rim and live footage mask makes one word read as two.
    for g in groups.values():
        if not any(k in g for k in ("x", "y", "s")):
            continue
        origin = g["f"][0]
        for layer in g["layers"]:
            lo, hi = layer["f"]
            # A word sprite scales about its ink centre, not its pen. Move that
            # centre through the group transform, preserving the layer's own motion.
            px, py = metrics(voices[layer["v"]], layer["t"])["c"]
            pivot = {"x":px/width, "y":py/height}
            for coord, offset in (("x", "x"), ("y", "y"), ("s", "s")):
                key = coord + "0" if layer["k"] == "join" and coord != "s" else coord
                base = layer.get(key, 1 if key == "s" else 0)
                values = []
                for f in range(lo, hi):
                    scale = A(g.get("s", 1), f, origin)
                    n = A(base, f, lo)
                    values.append(
                        n * scale
                        if key == "s"
                        else 0.5 + (n + pivot[coord] - 0.5) * scale - pivot[coord] + A(g.get(offset, 0), f, origin)
                    )
                layer[key] = values[0] if min(values) == max(values) else values

    for effect, word, frames, before in underlines:
        rects = []
        for f, old in zip(frames, before):
            rect = AR(effect["rect"], f, frames.start)
            new = item_box(word, voices, width, height, f)
            if old and new and old[2] > old[0] and old[3] > old[1]:
                rect = [new[i%2] + (value-old[i%2])*(new[i%2+2]-new[i%2])/(old[i%2+2]-old[i%2])
                        for i,value in enumerate(rect)]
            rects.append(rect)
        effect["rect"] = rects
    # Keep etched footage recognizable and its overlapping titles legible. Bound the
    # line treatment to an open band between the final text and cited source regions.
    for effect in scene["items"]:
        if effect.get("k") != "flash" or effect.get("mode") != "line":
            continue
        lo, hi = effect["f"]
        curves = []
        for f in range(lo, hi):
            left, top, right, bottom = AR(effect.get("rect"), f, lo) or [0.,0.,1.,1.]
            exclusions = list(fixed.get(f, []))
            exclusions += [frame_box(layer, f) for layer in active.get(f, [])]
            intervals = sorted((max(top,t-.015), min(bottom,b+.015)) for l,t,r,b in exclusions
                               if left < r and l < right and top < b+.015 and t-.015 < bottom)
            gaps, start = [], top
            for t,b in intervals:
                if start < t:
                    gaps.append((start,t))
                start = max(start,b)
            gaps.append((start,bottom))
            t,b = max(gaps, key=lambda span: span[1]-span[0])
            curves.append([left,t,right,b])
        if curves:
            effect["rect"] = curves[0] if all(c==curves[0] for c in curves) else curves
