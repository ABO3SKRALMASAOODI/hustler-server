"""Portrait editions of printed slides, using the upload's own picture and exact copy."""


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
        if not isinstance(text, str) or not text.strip() or not box or not compiler.is_hex(paper):
            continue
        if not compiler.font_covers(voice["font"], text):
            continue
        if shot.get("source_hold"):
            continue
        # A person who extends outside the selected picture remains on the
        # original layout. Normalised face boxes use the same source space.
        from .source_guard import _boxes
        if any(not (box[0] <= x and box[1] <= y and box[2] >= r and box[3] >= b)
               for x, y, r, b in _boxes(row)):
            continue
        start, end = shot["src"]
        at = row.get("representative_t")
        if not isinstance(at, (int, float)) or not start-.6 <= at <= end+.6:
            continue
        # A changing caption or second slide inside the span keeps playing from the upload.
        if any(start <= r.get("representative_t", -1) < end and r.get("visible_text") != text
               for r in rows.values() if isinstance(r.get("representative_t"), (int, float))):
            continue
        a, b = shot["f"]
        if (b-a) / l1["fps"] < max(.7, len(text.split()) / 5.5):
            continue
        if any(it.get("k") in ("card", "word") and it.get("role") != "cap"
               and it["f"][0] < b and it["f"][1] > a for it in l1["items"]):
            continue
        rate = (end-start) * l1["fps"] / (b-a)
        if not .25 <= rate <= 4.:
            continue
        lines = _lines(text, voice, width*.87)
        if not lines:
            continue
        line_step = 1.3 * voice["px"]/height
        type_height = line_step * len(lines)
        photo_h = min(.62, .79-type_height)
        if photo_h < .36:
            continue
        asset = l1["assets"]["main"]
        aspect = (box[2]-box[0])*asset["w"] / ((box[3]-box[1])*asset["h"])
        photo_w = min(1., photo_h * height/width * aspect)
        photo_h = photo_w * width/height / aspect
        photo_y = .48 - (photo_h+type_height+.045)/2
        key = shot["id"]
        paper = compiler.norm_hex(paper)
        plate = {"c0": paper, "c1": paper, "grain": 0.0}
        ink = compiler.ink_on(ctx, plate)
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
