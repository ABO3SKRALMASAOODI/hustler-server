"""A picture that carries text is shown whole, at every output frame (#1021, #3673; 26 Dec 2026).

p6944: the customer's 19 finished cards (4:5, text to their edges) were placed full-frame with
fit 'cover' through apply_edit_batch. Cover fills the frame by cutting the picture, so in 9:16 the
cards lost their left edge ("2.110" read ".110") and in 16:9 their headings and source lines; the
change to 16:9 left every card on cover. Captions printed over the cards' own text.

One step at the write boundary (ToolContext.write_edl), so every tool and the batch get it:

- each full-frame still overlay is measured once: its text lines (inpaint._line_mask, the same
  signal measure find_burned_text uses), and the colour of its edges;
- when the frame's cover crop would cut those lines, the overlay shows a plate instead: the
  picture whole, at the output frame's shape, on its own edge colour, kept out of the captions'
  band. The plate remembers its original (asset meta ``card_of``) and is drawn again from it when
  the output frame changes;
- the overlay carries where its text sits on the output frame (``text_box`` at ``text_box_ar``),
  and the one caption placement pass (caption_carry.plan) keeps captions off it.

A repair, never a refusal: the write always saves, and its result says what was redrawn.
"""
import hashlib
import os

# Share of a picture's pixels inside text lines for it to count as carrying text.
TEXT_MIN_SHARE = 0.01
# How far a line may run past the cover crop before it counts as cut (fraction of the picture).
CUT_TOL = 0.006
# Room around the whole picture on the plate (fraction of the frame's short side).
MARGIN = 0.04
PLATE_LONG_EDGE = 1920


def _cv():
    import cv2
    import numpy as np
    return cv2, np


def measure(img):
    """(text box [x0, y0, x1, y1] as fractions of the picture or None, edge colour (b, g, r))."""
    cv2, np = _cv()
    import inpaint
    h, w = img.shape[:2]
    mask = inpaint._line_mask(img)
    ring = max(2, int(round(min(w, h) * 0.02)))
    edge = np.concatenate([img[:ring].reshape(-1, 3), img[-ring:].reshape(-1, 3),
                           img[:, :ring].reshape(-1, 3), img[:, -ring:].reshape(-1, 3)])
    colour = tuple(int(v) for v in np.median(edge, axis=0))
    if mask is None or float((mask > 0).mean()) < TEXT_MIN_SHARE:
        return None, colour
    ys, xs = np.nonzero(mask)
    box = [xs.min() / float(w), ys.min() / float(h), (xs.max() + 1) / float(w), (ys.max() + 1) / float(h)]
    return [round(v, 4) for v in box], colour


def cover_rect(img_wh, out_wh, crop=None):
    """The part of the picture (fractions) a cover fit shows on a frame of out_wh."""
    x0, y0, x1, y1 = crop or (0.0, 0.0, 1.0, 1.0)
    w = (x1 - x0) * img_wh[0]
    h = (y1 - y0) * img_wh[1]
    a_out = out_wh[0] / float(out_wh[1])
    if w / h > a_out:   # wider than the frame: the sides go
        keep = (h * a_out) / img_wh[0]
        cx = (x0 + x1) / 2.0
        return [cx - keep / 2.0, y0, cx + keep / 2.0, y1]
    keep = (w / a_out) / img_wh[1]
    cy = (y0 + y1) / 2.0
    return [x0, cy - keep / 2.0, x1, cy + keep / 2.0]


def is_cut(text, shown):
    return (text[0] < shown[0] - CUT_TOL or text[1] < shown[1] - CUT_TOL
            or text[2] > shown[2] + CUT_TOL or text[3] > shown[3] + CUT_TOL)


def map_box(box, shown):
    """A box in picture fractions -> frame fractions, under a cover showing ``shown``."""
    sw, sh = shown[2] - shown[0], shown[3] - shown[1]
    out = [(box[0] - shown[0]) / sw, (box[1] - shown[1]) / sh,
           (box[2] - shown[0]) / sw, (box[3] - shown[1]) / sh]
    return [round(min(max(v, 0.0), 1.0), 4) for v in out]


def caption_band(edl):
    """(top, bottom) of the captions' usual band as frame fractions, or None without captions."""
    caps = edl.get("captions")
    if not isinstance(caps, dict) or not caps:
        return None
    try:
        import caption_carry
        y, _band = caption_carry.normal_place(edl, 0.0)
        half = caption_carry.CAP_HALF_H
        return max(0.0, float(y) - half), min(1.0, float(y) + half)
    except Exception:  # noqa: BLE001 - no band known: the plate uses the whole frame
        return None


def plate(img, out_wh, colour, band=None):
    """The picture whole on a frame-shaped plate of its own edge colour, clear of ``band``.
    Returns (plate image, where the picture sits on it as frame fractions)."""
    cv2, np = _cv()
    ow, oh = out_wh
    k = PLATE_LONG_EDGE / float(max(ow, oh))
    W, H = int(round(ow * k / 2)) * 2, int(round(oh * k / 2)) * 2
    m = MARGIN * min(W, H)
    region = [m, m, W - m, H - m]
    if band:
        top, bottom = band[0] * H, band[1] * H
        above, below = top - 2 * m, (H - m) - (bottom + m)
        if above >= below and above > 0.4 * H:
            region = [m, m, W - m, top - m]
        elif below > 0.4 * H:
            region = [m, bottom + m, W - m, H - m]
    rw, rh = region[2] - region[0], region[3] - region[1]
    ih, iw = img.shape[:2]
    s = min(rw / iw, rh / ih)
    pw, ph = max(2, int(iw * s)), max(2, int(ih * s))
    px = int(region[0] + (rw - pw) / 2)
    py = int(region[1] + (rh - ph) / 2)
    out = np.empty((H, W, 3), np.uint8)
    out[:] = colour
    out[py:py + ph, px:px + pw] = cv2.resize(img, (pw, ph), interpolation=cv2.INTER_AREA)
    return out, [px / W, py / H, (px + pw) / W, (py + ph) / H]


def _place_box(box, where):
    """A box in picture fractions -> frame fractions, for a picture drawn at ``where``."""
    w, h = where[2] - where[0], where[3] - where[1]
    return [round(where[0] + box[0] * w, 4), round(where[1] + box[1] * h, 4),
            round(where[0] + box[2] * w, 4), round(where[1] + box[3] * h, 4)]


# ------------------------------------------------------------------ the write step

def _asset(ctx, key):
    import db as dbx
    try:
        return ctx.db.run(dbx.asset_by_key, ctx.project_id, key) or {}
    except Exception:  # noqa: BLE001
        return {}


def _image(ctx, key):
    cv2, _np = _cv()
    import storage
    cache = getattr(ctx, "_card_fit_images", None)
    if cache is None:
        cache = {}
        ctx._card_fit_images = cache
    if key in cache:
        return cache[key]
    folder = os.path.join(getattr(ctx, "workdir", None) or "/tmp", "card_fit")
    os.makedirs(folder, exist_ok=True)
    local = os.path.join(folder, hashlib.sha1(str(key).encode()).hexdigest()[:16]
                         + (os.path.splitext(str(key))[1] or ".img"))
    if not os.path.exists(local):
        storage.download_to(key, local)
    img = cv2.imread(local, cv2.IMREAD_COLOR)
    cache[key] = (img, measure(img) if img is not None else (None, None))
    return cache[key]


def _store_plate(ctx, original, img, out_wh):
    cv2, _np = _cv()
    import db as dbx
    import storage
    ok, buf = cv2.imencode(".png", img)
    if not ok:
        raise ValueError("plate did not encode")
    data = buf.tobytes()
    sha = hashlib.sha256(data).hexdigest()
    key = f"fetched/{ctx.project_id}/card/{sha[:32]}.png"
    folder = os.path.join(getattr(ctx, "workdir", None) or "/tmp", "card_fit")
    os.makedirs(folder, exist_ok=True)
    local = os.path.join(folder, sha[:32] + ".png")
    with open(local, "wb") as f:
        f.write(data)
    if not _asset(ctx, key):
        storage.upload_file(local, key, "image/png")
        name = (original.get("meta") or {}).get("filename") or os.path.basename(original["storage_key"])
        ctx.db.run(dbx.insert_asset, ctx.project_id, "image_ref", key, bytes_=len(data),
                   width=img.shape[1], height=img.shape[0], sha256=sha,
                   meta={"filename": f"{name} (whole, {out_wh[0]}x{out_wh[1]})",
                         "card_of": original["storage_key"], "card_frame": list(out_wh)})
    return key


def _changed(item, before_items, frame_changed):
    if frame_changed:
        return True
    prev = before_items.get(item.get("id"))
    if not prev:
        return True
    return any(prev.get(k) != item.get(k) for k in ("asset_key", "fit", "source_crop"))


def repair(ctx, before, after):
    """(after, note). Every full-frame still overlay new or changed in this write (all of them when
    the output frame changed) is measured; one whose text the cover would cut is redrawn whole;
    each carries its text box for the captions. Never raises; a fault leaves the write as it was."""
    try:
        return _repair(ctx, before, after)
    except Exception as exc:  # noqa: BLE001 - the write saves as it came
        print(f"[card_fit] skipped: {type(exc).__name__}: {str(exc)[:160]}", flush=True)
        return after, ""


def _repair(ctx, before, after):
    from score import asks
    overlays = after.get("overlays") or []
    if not any(isinstance(o, dict) and o.get("kind") == "image" and o.get("fit") == "cover"
               for o in overlays):
        return after, ""
    index = getattr(ctx, "index", None) or {}
    out_wh = asks.output_size(after, index)
    if not out_wh:
        return after, ""
    before_wh = asks.output_size(before or {}, index) if before else None
    frame_changed = bool(before_wh) and list(before_wh) != list(out_wh)
    ar = round(out_wh[0] / float(out_wh[1]), 4)
    before_items = {o.get("id"): o for o in (before or {}).get("overlays") or [] if isinstance(o, dict)}
    band = caption_band(after)
    redrawn, measured = [], 0
    new_overlays = []
    for o in overlays:
        if not (isinstance(o, dict) and o.get("kind") == "image" and o.get("fit") == "cover"):
            new_overlays.append(o)
            continue
        stale = o.get("text_box_ar") is None or abs(float(o["text_box_ar"]) - ar) > 0.01
        if not (stale or _changed(o, before_items, frame_changed)):
            new_overlays.append(o)
            continue
        item = dict(o)
        row = _asset(ctx, item["asset_key"])
        original_key = (row.get("meta") or {}).get("card_of")
        original = _asset(ctx, original_key) if original_key else row
        if not original:
            new_overlays.append(o)
            continue
        img, (text, colour) = _image(ctx, original["storage_key"])
        if img is None:
            new_overlays.append(o)
            continue
        measured += 1
        ih, iw = img.shape[:2]
        crop = item.get("source_crop") if not original_key else None
        shown = cover_rect((iw, ih), out_wh, crop)
        if text and is_cut(text, shown):
            picture, where = plate(img, out_wh, colour, band)
            key = _store_plate(ctx, original, picture, out_wh)
            item["asset_key"] = key
            item.pop("source_crop", None)
            item["text_box"] = _place_box(text, where)
            redrawn.append(f"{item.get('id')} ({os.path.basename(original['storage_key'])[:40]})")
        elif original_key:
            # A plate whose frame no longer needs it: the original is whole under cover again.
            item["asset_key"] = original["storage_key"]
            item["text_box"] = map_box(text, shown) if text else []
        else:
            item["text_box"] = map_box(text, shown) if text else []
        item["text_box_ar"] = ar
        new_overlays.append(item)
    if not measured:
        return after, ""
    after = dict(after, overlays=new_overlays)
    if not redrawn:
        return after, ""
    return after, ("NOTE (saved): the frame's cover crop cut the text of " + ", ".join(redrawn)
                   + f"; each is now shown whole on its own background at {out_wh[0]}x{out_wh[1]}, "
                   "clear of the captions' band, and is fitted again if the output frame changes. "
                   "Captions keep off the text of every picture card.")
