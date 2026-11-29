"""Portrait editions of printed slides, using the upload's own picture and exact copy."""


def photo_layout(frame):
    """A bordered photograph on a uniform slide, measured in source coordinates."""
    import cv2
    import numpy as np
    h, w = frame.shape[:2]
    gray = cv2.cvtColor(frame, cv2.COLOR_BGR2GRAY)
    edges = cv2.Canny(gray, 35, 100)
    joined = cv2.morphologyEx(edges, cv2.MORPH_CLOSE, np.ones((3, 3), np.uint8))
    contours, _ = cv2.findContours(joined, cv2.RETR_LIST, cv2.CHAIN_APPROX_SIMPLE)
    choices = []
    for c in contours:
        x, y, cw, ch = cv2.boundingRect(c)
        if not (.18*w <= cw <= .87*w and .28*h <= ch <= .94*h):
            continue
        if cv2.contourArea(c) < .85*cw*ch or len(cv2.approxPolyDP(c, .015*cv2.arcLength(c, True), True)) != 4:
            continue
        inside = gray[y:y+ch, x:x+cw]
        if np.std(inside) < 28 or np.count_nonzero(edges[y:y+ch, x:x+cw]) < .055*cw*ch:
            continue
        outside = np.ones((h,w), dtype=bool)
        outside[y:y+ch, x:x+cw] = False
        paper = frame[outside].astype(np.int16)
        colour = np.median(paper[::4], axis=0)
        if np.mean(np.max(abs(paper-colour), axis=1) < 32) < .91:
            continue
        choices.append((cw*ch, [x/w,y/h,(x+cw)/w,(y+ch)/h],
                        "#" + "".join(f"{round(c):02X}" for c in reversed(colour))))
    if choices:
        _, box, paper = max(choices, key=lambda row: row[0])
        return {"picture": box, "paper": paper}
    return None


def printed_layout(frame, row):
    """Keep a photograph between measured header/footer lines, or rebuild plain paper."""
    import numpy as np
    from .source_guard import printed_lines
    lines = printed_lines({"text": row.get("text_geometry") or []})
    if not lines:
        return None
    h, w = frame.shape[:2]
    outside = np.ones((h, w), dtype=bool)
    for x, y, r, b in lines:
        outside[max(0,int(y*h)-2):min(h,int(b*h)+3), max(0,int(x*w)-2):min(w,int(r*w)+3)] = False
    pixels = frame[outside][::4].astype(int)
    if not len(pixels):
        return None
    colour = np.median(pixels, axis=0)
    paper = "#" + "".join(f"{round(c):02X}" for c in reversed(colour))
    if np.mean(np.max(abs(pixels-colour), axis=1) < 24) > .985:
        return {"paper": paper, "text_only": True}
    top = max((b+.015 for x,y,r,b in lines if b < .35), default=0.)
    bottom = min((y-.015 for x,y,r,b in lines if y > .65), default=1.)
    if (top or bottom < 1) and all(b <= top or y >= bottom for x,y,r,b in lines):
        return {"paper": paper, "picture": [0., top, 1., bottom]}
    return None


def measured(work, index, known, deadline):
    """Locate intact photographs for portrait typesetting on designed slides."""
    import os
    import time
    import cv2
    video = index.get("video") or {}
    if (not (index.get("source_typography") or {}).get("designed_layout") or
            video.get("width", 0) <= video.get("height", 0)):
        return known
    by_id = {r["id"]: r for r in known if isinstance(r, dict) and isinstance(r.get("id"), str)}
    rows = (index.get("visual_storyboard") or {}).get("evidence") or []
    cap = cv2.VideoCapture(os.path.join(work, "source.mp4"))
    try:
        for r in rows:
            if time.monotonic() >= deadline or not cap.isOpened():
                break
            eid, at = r.get("evidence_id"), r.get("representative_t")
            if not eid or eid in by_id or r.get("dense_ui") or not r.get("visible_text") or not isinstance(at, (int,float)):
                continue
            cap.set(cv2.CAP_PROP_POS_MSEC, 1000*at)
            ok, frame = cap.read()
            if ok:
                h, w = frame.shape[:2]
                sample = cv2.resize(frame, (640, max(1, round(640*h/w))), interpolation=cv2.INTER_AREA)
                layout = photo_layout(sample) or printed_layout(sample, r)
                if layout:
                    by_id[eid] = dict(layout, id=eid)
    finally:
        cap.release()
    return list(by_id.values())


def _picture(value):
    if not isinstance(value, (list, tuple)) or len(value) != 4:
        return None
    try:
        x, y, right, bottom = map(float, value)
    except (ValueError, TypeError):
        return None
    if 0 <= x < right <= 1 and 0 <= y < bottom <= 1 and right-x >= .15 and bottom-y >= .15:
        return [x, y, right, bottom]
    return None


def _lines(text, voice, width):
    from .compiler import text_px
    out = []
    for paragraph in text.split("|"):
        line = ""
        for word in paragraph.split():
            trial = (line + " " + word).strip()
            if line and text_px(trial, voice) > width:
                out.append(line)
                trial = word
            if text_px(trial, voice) > width:
                return []
            line = trial
        if line:
            out.append(line)
    return out


def compose(ctx, l1):
    from . import compiler
    index = ctx.index
    rows = {r.get("evidence_id"): r for r in (index.get("visual_storyboard") or {}).get("evidence") or []
            if isinstance(r, dict) and isinstance(r.get("evidence_id"), str)}
    layouts = {r["id"]: r for r in index.get("first_film_slides") or []
               if isinstance(r, dict) and isinstance(r.get("id"), str) and r["id"] in rows}
    width, height = l1["frame"]
    native = []
    made = []
    base = l1.get("voices", {}).get("a")
    if not base or width >= height:
        return made
    voice = dict(base, px=round(.037 * height), track=0)
    for shot in l1["items"]:
        eid = shot.get("slide_evidence")
        layout = layouts.get(eid)
        if not layout or shot.get("k") != "shot":
            continue
        row = rows[eid]
        text = row.get("visible_text")
        box = _picture(layout.get("picture"))
        paper = layout.get("paper")
        if not isinstance(text, str) or not text.strip() or (not box and not layout.get("text_only")) or not compiler.is_hex(paper):
            continue
        if not compiler.font_covers(voice["font"], text):
            continue
        # A person who extends outside the selected picture remains on the
        # original layout. Normalised face boxes use the same source space.
        from .source_guard import _boxes
        if any(not box or not (box[0] <= x and box[1] <= y and box[2] >= r and box[3] >= b)
               for x, y, r, b in _boxes(row)):
            continue
        start, end = shot["src"]
        at = row.get("representative_t")
        nearest = min((r for r in rows.values() if isinstance(r.get("representative_t"), (int, float))),
                      key=lambda r: abs(r["representative_t"]-(start+end)/2), default=None)
        if not isinstance(at, (int, float)) or (not start-.6 <= at <= end+.6 and
                (nearest is None or nearest.get("visible_text") != text or abs(at-(start+end)/2)>2.5)):
            continue
        # A changing caption or second slide inside the span keeps playing from the upload.
        if any(start <= r.get("representative_t", -1) < end and r.get("visible_text") != text
               for r in rows.values() if isinstance(r.get("representative_t"), (int, float))):
            continue
        a, b = shot["f"]
        if (b-a) / l1["fps"] < .7:
            continue
        if any(it.get("k") == "card"
               and it["f"][0] < b and it["f"][1] > a for it in l1["items"]):
            continue
        rate = (end-start) * l1["fps"] / (b-a)
        if rate <= 0 and box:
            # Sample a single native source frame over the output window.
            rate = l1["fps"] / ((b-a) * (index["video"].get("fps") or l1["fps"]))
        if rate > 4.:
            continue
        lines = _lines(text, voice, width*.87)
        if not lines:
            continue
        line_step = 1.3 * voice["px"]/height
        type_height = line_step * len(lines)
        photo_h = min(.62, .79-type_height)
        if type_height > .78 or (box and photo_h < .25):
            continue
        key = shot["id"]
        paper = compiler.norm_hex(paper)
        plate = {"c0": paper, "c1": paper, "grain": 0.0}
        ink = compiler.ink_on(ctx, plate)
        baseline = .48 - type_height/2 + voice["px"]/height
        if box:
            asset = l1["assets"]["main"]
            aspect = (box[2]-box[0])*asset["w"] / ((box[3]-box[1])*asset["h"])
            photo_w = min(1., photo_h * height/width * aspect)
            photo_h = photo_w * width/height / aspect
            photo_y = .48 - (photo_h+type_height+.045)/2
            native.append({"id": key+".photo", "k": "card", "f": [a,b], "pic": "main",
                           "src": [start,end], "rate": rate, "crop": box, "x": .5, "y": photo_y+photo_h/2,
                           "w": photo_w, "h": photo_h, "op": 1, "rot": 0, "z": 1})
            baseline = photo_y + photo_h + .045 + voice["px"]/height
        for i, line in enumerate(lines):
            native.append({"id": key+".print."+str(i), "k": "word", "f": [a,b], "on": a,
                           "v": "source_print", "t": line, "role": "source_print", "ink": ink,
                           "x": .065, "y": baseline+i*line_step})
        shot.update(pic="plate", plate=plate)
        for field in ("crop", "src", "source_full_frame", "reading_move"):
            shot.pop(field, None)
        made.append({"id": key, "evidence_id": eid, "words": text, "source_picture": box})
    if made:
        ctx.voices["source_print"] = l1["voices"]["source_print"] = voice
        l1["items"].extend(native)
    return made
