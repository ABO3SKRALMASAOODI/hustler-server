"""The delivered frame keeps a picture's subject and the source's printed text
whole (EDIT-CORE wave 4, 8 Dec 2026).

Two films of the wave-4 gate shipped a frame the editor's own check had named:

* p5740: the customer supplied a photo of Valentina with her hair down "AS
  REPLACED OF THE ORIGINAL". add_overlay(fit='cover') scaled the 1392x736
  photo up to the 9:16 frame and cut its centre: 68% of the width was lost,
  her long hair and the second child with it, and the opening title (placed
  against the faces of the footage the photo hid) sat on her face. The
  check's "reframe" finding went into the reply as a question.
* p5590: a fixed 9:16 crop at x 0.52 cut the source's FAITHFULL logo card to
  "ITHFUL" / "ALITY TOOL". The text was measured (spatial samples record
  text boxes) but only auto_reframe's per-shot track read it, and the frame
  the editor wrote last held one aim.

What this module does instead, at the source:

* cover_plan: how a still fills the frame when it covers the programme.
  The still's SUBJECT is measured (picture_subject: the people the person
  segmenter finds, hair included, and every detected head; face detection
  alone misses cartoon faces and found p5740's hair as a "face"). The
  cover crop slides to hold the whole subject, through the camera move's
  tightest moment. When no crop of the film's frame can hold it and the
  still replaces the WHOLE programme, the film's frame follows the picture
  (frame_for: the supported shape nearest the current one that holds the
  subject; 9 Dec, p5740: a thumbnail over a blurred copy is not "replaced",
  and the 9:16 crop cut her hair). Only a subject that no frame can hold is
  shown whole over a blurred copy of itself (fill 'contain'). The measured
  heads travel with the picture, so the keep-out places titles and
  captions off them (keepout.face_track).
* protect_printed_text: on every write, a crop that cuts through printed
  text that persists in a shot with no face slides to hold the text, or
  fits that shot whole (a pad_blur focus span) when the text is wider than
  the crop. The write saves and says what moved (owner, 16 Nov: repair and
  report, never refuse).
* repair_framing: the ask check's "reframe" findings are repaired by the
  product: a cover picture at that moment is shown whole, a camera move over
  a still keeps the whole still, and a face-less shot of the footage is
  fitted. The editor is told what was done.
"""

import copy
import os

SUBJECT_MIN_AREA = 0.015   # a segmented person smaller than this share of the still is not the subject
SUBJECT_PROB = 0.5          # the person segmenter's probability that counts as the person
HEAD_TOP = 0.15             # the top share of a segmented person whose widest row is its head's width
HEAD_ASPECT = 1.15          # a segmented person's head reaches down this many head widths from its top
MAIN_HEAD_SHARE = 0.85      # a crop centred on the main person's head that shows this share of it holds the head
# Frame shapes set_frame writes, as width / height ("source" is the upload's own).
RATIOS = {"9:16": 9 / 16, "4:5": 4 / 5, "1:1": 1.0, "16:9": 16 / 9}
MIN_LINE_W = 0.12     # printed lines narrower than this share of the frame are not a card or title
EDGE_Y = 0.02         # lines touching the frame's top or bottom edge are texture, not print
CUT_SHARE = 0.10      # a line is cut when at least this share of it is inside AND outside the crop
SAME_LINE_IOU = 0.5   # one printed line seen again in another sample of the shot

SUPPLIED_EXCLUDE = ("generated", "stock", "broll", "fetched", "director")


def supplied(asset):
    """True for a still the customer uploaded (not one the product made,
    fetched or found)."""
    meta = (asset or {}).get("meta") or {}
    return (asset or {}).get("kind") == "image_ref" and not any(
        meta.get(k) for k in SUPPLIED_EXCLUDE)


def _local(ctx, key):
    import storage
    folder = os.path.join(getattr(ctx, "workdir", None) or "/tmp", "frame_fit")
    os.makedirs(folder, exist_ok=True)
    local = os.path.join(folder, os.path.basename(str(key)) or "picture")
    if not os.path.exists(local):
        storage.download_to(key, local)
    return local


def picture_faces(path):
    """Face boxes (fractions of the picture) measured on a still: the
    keep-out's high-recall detector, else the index's sampler. [] when none."""
    try:
        import keepout
        found = keepout.detect_faces(path)
    except Exception:  # noqa: BLE001
        found = None
    if found is None:
        try:
            import spatial
            found = (spatial.analyze_frame(path) or {}).get("faces") or []
        except Exception:  # noqa: BLE001
            found = []
    return [[round(float(v), 4) for v in f[:4]] for f in found or [] if len(f) >= 4]


def picture_subject(path, faces=None):
    """{"box": [l, t, r, b] or None, "heads": [[l, t, r, b], ...], "main":
    {"box", "head"} or absent} measured on a still, in fractions of the
    picture: the union of the people the person segmenter finds (every one at
    least SUBJECT_MIN_AREA of the picture, hair and arms included) and the
    heads of the detected faces. A segmented person's head is the top of its
    silhouette, so a drawn face the face detector cannot read still has a
    head the keep-out avoids. ``main`` is the largest segmented person, the
    one a crop keeps when no crop holds everyone (p5740: Valentina, not the
    child across the table). With no segmenter the detected heads alone are
    the subject, as before."""
    from score import asks
    faces = picture_faces(path) if faces is None else faces
    heads = [list(asks.head_box(f)) for f in faces]
    people = []
    main = None
    try:
        import cv2
        import numpy as np
        import personseg
        if personseg.available():
            img = cv2.imread(str(path))
            if img is not None:
                h, w = img.shape[:2]
                prob = cv2.resize(personseg.segment(img, cv2), (w, h))
                mask = (prob >= SUBJECT_PROB).astype(np.uint8)
                n, labels, stats, _c = cv2.connectedComponentsWithStats(mask, 8)
                for k in range(1, n):
                    x, y, bw, bh, area = (int(v) for v in stats[k])
                    if area < SUBJECT_MIN_AREA * w * h:
                        continue
                    person = [x / w, y / h, (x + bw) / w, (y + bh) / h]
                    people.append(person)
                    # a head is about as tall as the silhouette is wide near its top
                    top = labels[y:y + max(1, int(HEAD_TOP * bh))] == k
                    reach = min(bh, max(1, int(round(HEAD_ASPECT * top.sum(axis=1).max()))))
                    cols = np.where((labels[y:y + reach] == k).any(axis=0))[0]
                    head = None
                    if cols.size:
                        head = [cols[0] / w, y / h, (cols[-1] + 1) / w, (y + reach) / h]
                        heads.append(head)
                    if main is None or area > main[0]:
                        main = (area, person, head or person)
    except Exception as exc:  # noqa: BLE001 - the detected heads stand alone
        print(f"[frame_fit] subject of {str(path)[-60:]} not segmented: "
              f"{type(exc).__name__}: {str(exc)[:120]}", flush=True)
    boxes = people + heads
    box = None
    if boxes:
        box = [min(b[0] for b in boxes), min(b[1] for b in boxes),
               max(b[2] for b in boxes), max(b[3] for b in boxes)]
        box = [round(min(max(v, 0.0), 1.0), 4) for v in box]
    out = {"box": box, "heads": [[round(float(v), 4) for v in b] for b in heads]}
    if main is not None and len(people) > 1:
        out["main"] = {"box": [round(float(v), 4) for v in main[1]],
                       "head": [round(float(v), 4) for v in main[2]]}
    return out


def _window(a_img, a_out):
    """(share of the still's width, share of its height) a cover of a frame
    of aspect ``a_out`` shows."""
    return (a_out / a_img, 1.0) if a_img >= a_out else (1.0, a_img / a_out)


def _hold(a_img, a_out, box, margin=1.0):
    """(source_crop or None, fits): the cover crop slid so the subject box
    sits inside its centre 1/margin (where a push toward the centre ends);
    None when the centre crop already holds it."""
    if not box:
        return None, True
    wf, hf = _window(a_img, a_out)
    cx = min(max((box[0] + box[2]) / 2.0, wf / 2.0), 1.0 - wf / 2.0)
    cy = min(max((box[1] + box[3]) / 2.0, hf / 2.0), 1.0 - hf / 2.0)
    iw, ih = wf / margin / 2.0, hf / margin / 2.0
    if box[0] < cx - iw - 0.005 or box[2] > cx + iw + 0.005 \
            or box[1] < cy - ih - 0.005 or box[3] > cy + ih + 0.005:
        return None, False
    if abs(cx - 0.5) < 0.005 and abs(cy - 0.5) < 0.005:
        return None, True
    return [round(cx - wf / 2.0, 4), round(cy - hf / 2.0, 4),
            round(cx + wf / 2.0, 4), round(cy + hf / 2.0, 4)], True


def _slide(a_img, a_out, heads):
    """(source_crop or None, heads fit): the cover crop slid to hold every
    head box, None when the centre crop already holds them."""
    if not heads:
        return None, True
    u = [min(h[0] for h in heads), min(h[1] for h in heads),
         max(h[2] for h in heads), max(h[3] for h in heads)]
    return _hold(a_img, a_out, u)


def _hold_main(a_img, a_out, main, margin=1.0):
    """(source_crop or None, margin) of a cover crop that keeps the main
    person: the whole person, else the whole head (hair included), else a
    crop centred on the head that shows at least MAIN_HEAD_SHARE of it each
    way (a head estimate reaches into the shoulders); None when even that
    cuts it. The tighter move first, then the still frame (margin 1.0)."""
    for box in (main.get("box"), main.get("head")):
        if not box:
            continue
        for m in (margin, 1.0) if margin > 1.0 else (1.0,):
            crop, fits = _hold(a_img, a_out, box, m)
            if fits:
                return crop, m
    head = main.get("head")
    if not head:
        return None
    wf, hf = _window(a_img, a_out)
    cx = min(max((head[0] + head[2]) / 2.0, wf / 2.0), 1.0 - wf / 2.0)
    # the crown stays in: a tall head shows from its top down
    cy = min(max(min((head[1] + head[3]) / 2.0, head[1] + hf / 2.0), hf / 2.0), 1.0 - hf / 2.0)
    win = [cx - wf / 2.0, cy - hf / 2.0, cx + wf / 2.0, cy + hf / 2.0]
    for a, b in ((0, 2), (1, 3)):
        size = head[b] - head[a]
        seen = min(head[b], win[b]) - max(head[a], win[a])
        if size > 0 and seen < MAIN_HEAD_SHARE * size:
            return None
    if abs(cx - 0.5) < 0.005 and abs(cy - 0.5) < 0.005:
        return None, 1.0
    return [round(v, 4) for v in win], 1.0


def frame_for(a_img, box, a_now, source_ar, margin=1.0):
    """The frame shape a whole programme of this still takes when the
    current one (aspect ``a_now``) cannot hold its subject under a cover:
    the supported shape nearest the current one in which it can, as
    (ratio name, aspect) with ratio "source" for the upload's own shape;
    None when no shape holds it."""
    shapes = dict(RATIOS)
    if source_ar:
        for name, ar in list(shapes.items()):
            if abs(ar - source_ar) / source_ar < 0.02:
                del shapes[name]
        shapes["source"] = float(source_ar)
    import math
    best = None
    for name, ar in shapes.items():
        if not _hold(a_img, ar, box, margin)[1]:
            continue
        d = abs(math.log(ar / a_now))
        if best is None or d < best[0]:
            best = (d, name, ar)
    return (best[1], best[2]) if best else None


def cover_plan(ctx, asset, out_size, margin=1.0, whole=False, source_ar=None):
    """How a still that covers the programme fills the frame:
    {"source_crop", "fill", "faces", "picture_ar", "subject", "focus",
    "frame", "note"} (absent keys: the plain cover). ``margin`` is the
    camera move's zoom at its tightest (the subject must stay in frame
    through it); ``whole`` says the still replaces the whole programme, so
    the frame may follow it (``frame``: the ratio name for set_frame, with
    "source" the upload's own shape). Never raises: an unreadable picture
    plans nothing."""
    try:
        if not out_size or (asset or {}).get("kind") != "image_ref":
            return {}
        import cv2
        local = _local(ctx, asset["storage_key"])
        img = cv2.imread(local)
        if img is None:
            return {}
        h_px, w_px = img.shape[:2]
        a_img = w_px / float(h_px)
        a_out = float(out_size[0]) / float(out_size[1])
        subject = picture_subject(local)
        box = subject["box"]
        plan = {"faces": subject["heads"] or None, "picture_ar": round(a_img, 4),
                "subject": box}
        if box:
            plan["focus"] = [round((box[0] + box[2]) / 2.0, 4), round((box[1] + box[3]) / 2.0, 4)]
        if min(a_img, a_out) / max(a_img, a_out) >= 0.98:
            return plan
        crop, fits = _hold(a_img, a_out, box, margin)
        if not fits and margin > 1.0:
            # a smaller move keeps the subject: the still frame first
            crop, fits = _hold(a_img, a_out, box)
            if fits:
                plan["margin"] = 1.0
        if fits:
            if crop:
                plan["source_crop"] = crop
            return plan
        main = subject.get("main")
        held = _hold_main(a_img, a_out, main, margin) if main else None
        if held is not None:
            # no crop holds everyone: the frame fills with the main person,
            # head and hair whole (p5740: a 16:9 band over a blur instead)
            crop, m = held
            if crop:
                plan["source_crop"] = crop
            if m < margin:
                plan["margin"] = 1.0
            head = main.get("head") or main["box"]
            wf, _hf = _window(a_img, a_out)
            cx = (crop[0] + crop[2]) / 2.0 if crop else 0.5
            plan["focus"] = [round(cx, 4), round((head[1] + head[3]) / 2.0, 4)]
            plan["main"] = main
            plan["note"] = (
                f"The picture ({w_px}x{h_px}) fills the frame on its main person (x {main['box'][0]:.2f}-"
                f"{main['box'][2]:.2f} of the picture, the largest the segmenter found), head and hair "
                f"whole; no crop of this frame holds everyone (x {box[0]:.2f}-{box[2]:.2f}).")
            return plan
        if whole:
            shape = frame_for(a_img, box, a_out, source_ar, margin) or \
                frame_for(a_img, box, a_out, source_ar)
            if shape:
                name, ar = shape
                plan["frame"] = name
                crop, _fits = _hold(a_img, ar, box)
                if crop:
                    plan["source_crop"] = crop
                plan["note"] = (
                    f"The supplied picture ({w_px}x{h_px}) replaces the whole film, and no crop of the "
                    f"current frame holds its subject (x {box[0]:.2f}-{box[2]:.2f}, y {box[1]:.2f}-"
                    f"{box[3]:.2f} of the picture, measured), so the film's frame now follows the picture "
                    f"({'its upload shape' if name == 'source' else name}) and the picture fills it.")
                return plan
        plan.update(fill="contain", note=(
            f"The picture ({w_px}x{h_px}) is shown WHOLE over a blurred copy of itself: its measured "
            "subject does not fit a crop that fills this frame."))
        return plan
    except Exception as exc:  # noqa: BLE001 - the renderer's centre crop, as before
        print(f"[frame_fit] cover plan for {str((asset or {}).get('storage_key'))[:60]} skipped: "
              f"{type(exc).__name__}: {str(exc)[:120]}", flush=True)
        return {}


def source_aspect(ctx):
    """The upload's own picture shape (width / height), or None."""
    video = (getattr(ctx, "index", None) or {}).get("video") or {}
    try:
        w, h = float(video["width"]), float(video["height"])
        if int(video.get("rotation") or 0) % 180 == 90:
            w, h = h, w
        return w / h if w > 0 and h > 0 else None
    except (KeyError, TypeError, ValueError):
        return None


def set_shape(edl, name):
    """Write the frame a whole-programme picture follows into ``edl``
    (mutates; "source" is the upload's own frame)."""
    if name == "source":
        edl["frame"] = None
    else:
        edl["frame"] = {"ratio": name, "mode": "crop"}


def whole_programme(edl, a, b):
    """True when program [a, b] is the whole film."""
    try:
        from timeline import Timeline
        prog = Timeline(edl.get("keep") or [], edl.get("inserts") or [], edl.get("speed") or []).out_duration
    except Exception:  # noqa: BLE001
        return False
    return float(a) <= 0.05 and float(b) >= prog - 0.05


# ---------------------------------------------------------------- focus spans

def set_span(frame, t0, t1, mode=None, x=None, y=None):
    """Write one focus_track span over SOURCE [t0, t1] (overlapping spans are
    trimmed around it, follow paths inside it dropped). Mutates ``frame``."""
    t0, t1 = round(float(t0), 3), round(float(t1), 3)
    out = []
    for sp in frame.get("focus_track") or []:
        a, b = float(sp["t0"]), float(sp["t1"])
        if b <= t0 or a >= t1:
            out.append(dict(sp))
            continue
        if t0 - a > 0.01:
            out.append(dict(sp, t1=t0))
        if b - t1 > 0.01:
            out.append(dict(sp, t0=t1))
    span = {"t0": t0, "t1": t1, "x": x, "y": y, "mode": mode}
    out.append({k: v for k, v in span.items() if v is not None})
    frame["focus_track"] = sorted(out, key=lambda sp: float(sp["t0"]))
    follow = [sp for sp in frame.get("follow") or []
              if float(sp.get("t1", 0)) <= t0 or float(sp.get("t0", 0)) >= t1]
    frame["follow"] = follow or None


def _samples(ctx):
    sidecar = getattr(ctx, "_spatial", None) or \
        ((getattr(ctx, "index", None) or {}).get("spatial") or {})
    return [s for s in (sidecar or {}).get("samples") or [] if isinstance(s, dict)]


def _iou(a, b):
    ix = max(0.0, min(a[2], b[2]) - max(a[0], b[0]))
    iy = max(0.0, min(a[3], b[3]) - max(a[1], b[1]))
    inter = ix * iy
    union = (a[2] - a[0]) * (a[3] - a[1]) + (b[2] - b[0]) * (b[3] - b[1]) - inter
    return inter / union if union > 0 else 0.0


def _cut(line, win):
    area = (line[2] - line[0]) * (line[3] - line[1])
    if area <= 0:
        return False
    ix = max(0.0, min(line[2], win[2]) - max(line[0], win[0]))
    iy = max(0.0, min(line[3], win[3]) - max(line[1], win[1]))
    inside = ix * iy / area
    return CUT_SHARE <= inside <= 1.0 - CUT_SHARE


def _printed(rows):
    """The printed lines a face-less shot holds: wide, off the frame's edges,
    seen again in another sample of the shot (one sample speaks for itself)."""
    from score.source_guard import printed_lines
    per = []
    for row in rows:
        per.append([tuple(float(v) for v in l) for l in printed_lines(row)
                    if l[2] - l[0] >= MIN_LINE_W and l[1] >= EDGE_Y and l[3] <= 1 - EDGE_Y])
    if len(per) == 1:
        return per[0]
    kept = []
    for i, lines in enumerate(per):
        for l in lines:
            if any(_iou(l, k) >= SAME_LINE_IOU for k in kept):
                continue
            if any(_iou(l, m) >= SAME_LINE_IOU for j, other in enumerate(per) if j != i for m in other):
                kept.append(l)
    return kept


def _geometry(ctx, edl):
    import renderer
    frame = edl.get("frame") if isinstance(edl.get("frame"), dict) else None
    if not frame or (frame.get("ratio") or "source") == "source" or frame.get("picture") \
            or edl.get("canvas") or not getattr(ctx, "has_main_video", False):
        return None
    video = (getattr(ctx, "index", None) or {}).get("video") or {}
    try:
        sw, sh = float(video["width"]), float(video["height"])
        W, H = renderer.frame_dims(sw, sh, str(frame.get("ratio")), delivery=True)
    except (KeyError, TypeError, ValueError, ZeroDivisionError):
        return None
    return sw, sh, W, H


def protect_printed_text(ctx, before, after):
    """(edl, note): the crop slides to hold, or fits, a face-less shot whose
    persistent printed text it cuts through. Runs when the frame, the keep
    or the inserts changed; anything unmeasurable leaves the edit as it is."""
    try:
        if not isinstance(after, dict):
            return after, ""
        if all((before or {}).get(k) == after.get(k) for k in ("frame", "keep", "inserts")):
            return after, ""
        geo = _geometry(ctx, after)
        samples = _samples(ctx) if geo else []
        if not geo or not samples or not after.get("keep"):
            return after, ""
        import agent_tools
        sw, sh, W, H = geo
        keep = [(float(a), float(b)) for a, b in after["keep"]]
        repaired = copy.deepcopy(after)
        frame = repaired["frame"]
        notes = []
        for a, b, frags, lo, hi in agent_tools._shot_windows(ctx, keep):
            rows = [s for s in samples
                    if any(f0 - 1e-3 <= float(s.get("t", -1)) <= f1 + 1e-3 for f0, f1 in frags)]
            if not rows or any(s.get("faces") for s in rows):
                continue
            lines = _printed(rows)
            if not lines:
                continue
            wins = [w for w in (agent_tools._crop_window_at(repaired, float(s["t"]), sw, sh, W, H)
                                for s in rows) if w]
            if not wins or not any(_cut(l, w) for l in lines for w in wins):
                continue
            win = wins[len(wins) // 2]
            cw, ch = win[2] - win[0], win[3] - win[1]
            u = (min(l[0] for l in lines), min(l[1] for l in lines),
                 max(l[2] for l in lines), max(l[3] for l in lines))
            if u[2] - u[0] <= cw - 0.02 and u[3] - u[1] <= ch - 0.02:
                cx, cy = (win[0] + win[2]) / 2.0, (win[1] + win[3]) / 2.0
                cx = min(max(cx, u[2] - cw / 2.0 + 0.01), u[0] + cw / 2.0 - 0.01)
                cy = min(max(cy, u[3] - ch / 2.0 + 0.01), u[1] + ch / 2.0 - 0.01)
                set_span(frame, lo, hi, "crop", round(cx, 3), round(cy, 3))
                how = f"the crop slid to x={cx:.3f} to hold it"
            else:
                set_span(frame, lo, hi, "pad_blur")
                how = ("it is wider than the crop, so that shot is fitted whole over a blurred "
                       "copy of itself")
            notes.append(f"source {lo:g}-{hi:g}s: printed text at x {u[0]:.2f}-{u[2]:.2f} of the "
                         f"source was cut by the {frame.get('ratio')} crop; {how}")
        if not notes:
            return after, ""
        return repaired, ("PRINTED TEXT KEPT WHOLE (measured on the source frames): "
                          + "; ".join(notes) + ".")
    except Exception as exc:  # noqa: BLE001 - the write saves as written
        print(f"[frame_fit] printed-text check skipped: {type(exc).__name__}: {str(exc)[:160]}",
              flush=True)
        return after, ""


# ------------------------------------------------- the check's reframe findings

def _top_cover(edl, t):
    hit = None
    for n, o in enumerate(edl.get("overlays") or []):
        try:
            if o.get("fit") not in ("cover", "picture") or o.get("screen"):
                continue
            a = float(o["start"])
            if a - 0.05 <= t <= a + float(o["duration_s"]) + 0.05:
                hit = (n, o)
        except (KeyError, TypeError, ValueError):
            continue
    return hit


def _still_move(edl, t):
    for n, it in enumerate(edl.get("fx") or []):
        try:
            if it.get("kind") == "ken_burns" and (it.get("source") or {}).get("kind") == "asset" \
                    and float(it["start"]) - 0.05 <= t <= float(it["end"]) + 0.05:
                return n, it
        except (KeyError, TypeError, ValueError):
            continue
    return None


def _replan(ctx, edl, key, a, b, margin, may_shape):
    """cover_plan for the still under a reframe finding, in the film's frame."""
    if not key:
        return {}
    from score import asks
    return cover_plan(ctx, {"kind": "image_ref", "storage_key": key},
                      asks.output_size(edl, getattr(ctx, "index", None) or {}) or [9, 16],
                      margin=margin, whole=may_shape and whole_programme(edl, a, b),
                      source_ar=source_aspect(ctx))


def repair_framing(ctx, rows):
    """Repair the ask check's 'reframe' findings on the film (rows are
    asks.harm rows: at_s in film seconds). Writes one version when anything
    changed; returns the notes for the editor ([] when nothing applied)."""
    try:
        texts = [float(r["at_s"]) for r in rows or [] if r.get("fix") == "move_text"
                 and isinstance(r.get("at_s"), (int, float))]
        rows = [r for r in rows or [] if r.get("fix") == "reframe"
                and isinstance(r.get("at_s"), (int, float))]
        if not rows and not texts:
            return []
        from timeline import Timeline
        edl = copy.deepcopy(ctx.latest_edl()["json"])
        notes, windows = [], []
        for r in rows:
            t = float(r["at_s"])
            top = _top_cover(edl, t)
            if top is not None:
                n, o = top
                if o.get("kind") != "image" or o.get("fill") == "contain":
                    continue
                a = float(o["start"])
                b = a + float(o["duration_s"])
                plan = _replan(ctx, edl, o["asset_key"], a, b, 1.0, o.get("fit") == "cover")
                was = (o.get("fill"), o.get("source_crop"))
                o = dict(o, faces=plan.get("faces") or o.get("faces"),
                         picture_ar=plan.get("picture_ar") or o.get("picture_ar"))
                if plan.get("frame"):
                    set_shape(edl, plan["frame"])
                    o.update(fill=None, source_crop=plan.get("source_crop"))
                    how = f"fills the frame, which now follows it ({plan['frame']})"
                elif plan.get("fill") != "contain" and (None, plan.get("source_crop")) != was \
                        and plan.get("subject"):
                    o.update(fill=None, source_crop=plan.get("source_crop"))
                    how = "fills the frame with its measured subject whole"
                else:
                    # the measured framing is what the eye saw cut: the whole picture
                    o.update(fill="contain", source_crop=None)
                    how = "is now shown whole over a blurred copy of itself"
                edl["overlays"][n] = o
                windows.append((a, b))
                notes.append(f"picture {o.get('id')} at {a:g}-{b:g}s {how}")
                continue
            move = _still_move(edl, t)
            if move is not None:
                n, it = move
                mv = dict(it.get("move") or {})
                if mv.get("fit") == "contain":
                    continue
                a, b = float(it["start"]), float(it["end"])
                margin = 1.0
                try:
                    import depth_fx
                    margin = depth_fx.ken_burns_margin(mv)
                except Exception:  # noqa: BLE001
                    pass
                plan = _replan(ctx, edl, (it.get("source") or {}).get("asset_key"), a, b, margin, True)
                focus = plan.get("focus")
                held = focus and [mv.get("focus_x"), mv.get("focus_y")] == list(focus)
                it = dict(it, faces=plan.get("faces") or it.get("faces"),
                          picture_ar=plan.get("picture_ar") or it.get("picture_ar"))
                if plan.get("frame") and focus:
                    set_shape(edl, plan["frame"])
                    mv.update(focus_x=focus[0], focus_y=focus[1])
                    how = f"fills the frame, which now follows it ({plan['frame']})"
                elif plan.get("fill") != "contain" and focus and not held:
                    mv.update(focus_x=focus[0], focus_y=focus[1])
                    how = "fills the frame with the still's measured subject whole"
                else:
                    mv.update(fit="contain")
                    how = "now keeps the whole picture in frame"
                edl["fx"][n] = dict(it, move=mv)
                windows.append((a, b))
                notes.append(f"the camera move over the still {it.get('id')} {how}")
                continue
            geo = _geometry(ctx, edl)
            if not geo:
                continue
            tl = Timeline(edl.get("keep") or [], edl.get("inserts") or [], edl.get("speed") or [])
            src = tl.out_to_src(t)
            if src is None:
                continue
            import agent_tools
            shot = next((w for w in agent_tools._shot_windows(ctx, edl["keep"])
                         if w[3] - 1e-3 <= src <= w[4] + 1e-3), None)
            if shot is None:
                continue
            lo, hi = shot[3], shot[4]
            if any(s.get("faces") for s in _samples(ctx) if lo <= float(s.get("t", -1)) <= hi):
                continue      # a person's framing: the follow and the editor own it
            if agent_tools._crop_window_at(edl, src, *geo) is None:
                continue      # already fitted
            set_span(edl["frame"], lo, hi, "pad_blur")
            p = (tl.src_to_out(max(lo, shot[0])), tl.src_to_out(min(hi, shot[1]) - 1e-3))
            windows.append((p[0] or t, p[1] or t))
            notes.append(f"the shot at {t:g}s (source {lo:g}-{hi:g}s) is fitted whole over a "
                         "blurred copy of itself")
        import motion_tools
        moved = []
        for t in texts:
            # a title on a face the check saw: the keep-out every graphic's
            # write runs places it again off the faces on screen there
            moved += motion_tools.keep_out_under_camera(ctx, edl, max(0.0, t - 0.5), t + 0.5,
                                                        why="the check's finding")
        if not notes and not moved:
            return []
        for a, b in windows:
            moved += motion_tools.keep_out_under_camera(ctx, edl, a, b, why="the repaired framing")
        res = ctx.write_edl(edl, "the check's framing findings repaired: "
                            + "; ".join(notes or ["titles moved off the faces"]))
        if not str(res).startswith("EDL v"):
            return []
        head = (["FRAMING REPAIRED by the product (the check saw a subject or printed text cut): "
                 + "; ".join(notes) + ". Render to see it; nothing else changed."] if notes else [])
        return head + moved
    except Exception as exc:  # noqa: BLE001 - the editor's note stands as before
        print(f"[frame_fit] framing repair skipped: {type(exc).__name__}: {str(exc)[:160]}", flush=True)
        return []
