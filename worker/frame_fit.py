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

* cover_plan: how a still fills the frame when it covers the programme. A
  picture the customer supplied that a cover crop would cut hard (it keeps
  under WHOLE_KEEP of its long side) is shown whole over a blurred copy of
  itself (overlay fill 'contain'); any picture whose measured heads cannot
  all fit the crop window is too; otherwise the crop slides to hold the
  heads. The picture's measured faces travel with the overlay, so the
  keep-out places titles and captions off them (keepout.face_track).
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

WHOLE_KEEP = 0.75     # a cover keeping less of a supplied picture's long side than this shows it whole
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


def _slide(a_img, a_out, heads):
    """(source_crop or None, heads fit): the cover crop slid to hold every
    head box, None when the centre crop already holds them."""
    if not heads:
        return None, True
    u = (min(h[0] for h in heads), min(h[1] for h in heads),
         max(h[2] for h in heads), max(h[3] for h in heads))
    if a_img < a_out:          # taller than the frame: the crop slides up or down
        hf = a_img / a_out
        if u[3] - u[1] > hf + 0.005:
            return None, False
        top = (1.0 - hf) / 2.0
        if u[1] >= top - 0.005 and u[3] <= top + hf + 0.005:
            return None, True
        top = min(max(u[1] - (hf - (u[3] - u[1])) * 0.3, 0.0), 1.0 - hf)
        return [0.0, round(top, 4), 1.0, round(top + hf, 4)], True
    wf = a_out / a_img         # wider than the frame: the crop slides sideways
    if u[2] - u[0] > wf + 0.005:
        return None, False
    left = (1.0 - wf) / 2.0
    if u[0] >= left - 0.005 and u[2] <= left + wf + 0.005:
        return None, True
    left = min(max((u[0] + u[2]) / 2.0 - wf / 2.0, 0.0), 1.0 - wf)
    return [round(left, 4), 0.0, round(left + wf, 4), 1.0], True


def cover_plan(ctx, asset, out_size):
    """How a still that covers the programme fills the frame:
    {"source_crop", "fill", "faces", "picture_ar", "note"} (absent keys:
    the plain cover). Never raises: an unreadable picture plans nothing."""
    try:
        if not out_size or (asset or {}).get("kind") != "image_ref":
            return {}
        import cv2
        from score import asks
        local = _local(ctx, asset["storage_key"])
        img = cv2.imread(local)
        if img is None:
            return {}
        h_px, w_px = img.shape[:2]
        a_img = w_px / float(h_px)
        a_out = float(out_size[0]) / float(out_size[1])
        faces = picture_faces(local)
        plan = {"faces": faces or None, "picture_ar": round(a_img, 4)}
        keep = min(a_img, a_out) / max(a_img, a_out)
        if keep >= 0.98:
            return plan
        heads = [asks.head_box(f) for f in faces]
        if supplied(asset) and keep < WHOLE_KEEP:
            plan.update(fill="contain", note=(
                f"The supplied picture ({w_px}x{h_px}) is shown WHOLE, fitted over a blurred copy of "
                f"itself: filling the frame would have cut {100 * (1 - keep):.0f}% of it away."))
            return plan
        crop, fits = _slide(a_img, a_out, heads)
        if not fits:
            plan.update(fill="contain", note=(
                f"The picture is shown WHOLE over a blurred copy of itself: its {len(heads)} measured "
                "heads do not all fit a crop that fills the frame."))
            return plan
        if crop:
            plan["source_crop"] = crop
        return plan
    except Exception as exc:  # noqa: BLE001 - the renderer's centre crop, as before
        print(f"[frame_fit] cover plan for {str((asset or {}).get('storage_key'))[:60]} skipped: "
              f"{type(exc).__name__}: {str(exc)[:120]}", flush=True)
        return {}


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


def repair_framing(ctx, rows):
    """Repair the ask check's 'reframe' findings on the film (rows are
    asks.harm rows: at_s in film seconds). Writes one version when anything
    changed; returns the notes for the editor ([] when nothing applied)."""
    try:
        rows = [r for r in rows or [] if r.get("fix") == "reframe"
                and isinstance(r.get("at_s"), (int, float))]
        if not rows:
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
                o = dict(o, fill="contain", source_crop=None)
                if not o.get("picture_ar"):
                    plan = cover_plan(ctx, {"kind": "image_ref", "storage_key": o["asset_key"]}, [9, 16])
                    o["faces"], o["picture_ar"] = plan.get("faces"), plan.get("picture_ar")
                edl["overlays"][n] = o
                a = float(o["start"])
                windows.append((a, a + float(o["duration_s"])))
                notes.append(f"picture {o.get('id')} at {a:g}-{windows[-1][1]:g}s is now shown whole "
                             "over a blurred copy of itself")
                continue
            move = _still_move(edl, t)
            if move is not None:
                n, it = move
                if (it.get("move") or {}).get("fit") == "contain":
                    continue
                it = dict(it, move=dict(it.get("move") or {}, fit="contain"))
                edl["fx"][n] = it
                windows.append((float(it["start"]), float(it["end"])))
                notes.append(f"the camera move over the still {it.get('id')} now keeps the whole "
                             "picture in frame")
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
        if not notes:
            return []
        import motion_tools
        moved = []
        for a, b in windows:
            moved += motion_tools.keep_out_under_camera(ctx, edl, a, b, why="the repaired framing")
        res = ctx.write_edl(edl, "the check's framing findings repaired: " + "; ".join(notes))
        if not str(res).startswith("EDL v"):
            return []
        return ["FRAMING REPAIRED by the product (the check saw a subject or printed text cut): "
                + "; ".join(notes) + ". Render to see it; nothing else changed."] + moved
    except Exception as exc:  # noqa: BLE001 - the editor's note stands as before
        print(f"[frame_fit] framing repair skipped: {type(exc).__name__}: {str(exc)[:160]}", flush=True)
        return []
