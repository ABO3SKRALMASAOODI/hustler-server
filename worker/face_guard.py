"""Patches and overlays keep faces whole (lane EDIT-SWITCH, 14 Nov 2026).

On the Gauntlet's replays of real requests (.valmera/week-1112/lanes/EDIT-MODEL/table.json):

* p5518, "remove the watermark": gpt-6.1-sol and gpt-6.1-terra each repainted a rectangle that
  lay across the presenter's eye (erase_region, fill text). A repaint rebuilds a picture from what
  is around it; it cannot rebuild an eye, so the face came out smeared.
* p5533, "make the background dark like the curtain, except the floor": Haiku and gpt-5.5 laid a
  dark rectangle (add_region_effect exposure) over the top 70% of the frame, dimming the dancers
  themselves, and gpt-5.5 called it done.

Neither is a question of which model edits: a tool let a rectangle land on a person. So before the
write, the tools measure the faces under the rectangle, and a rectangle that covers one is not
written:

* a repaint (erase_region, erase_burned_text) that meets a face is split (#2369, 5 Dec): what
  lies off the face is erased as asked, and what lies on it is repainted face-safe (only the
  mark's persistent ink, from the clean plate of neighbouring frames), and the tool reports which;
* a regional effect (add_region_effect on a rect / ellipse / polygon) over a face is written only
  when the editor says the customer asked for exactly that (``on_face`` true): the model reads the
  request, the code measures the frame. add_region_effect's own ``face`` region is that choice
  made explicitly, and blur_region stays the censor a customer asks for to hide a face.

Faces are measured on the exact frames (keepout.detect_faces: YuNet, else the cascades), on the
source for source-space rectangles and through the render's geometry (keepout.face_track) for
output-space ones. A context that cannot decode the footage measures nothing and writes as before:
the guard never blocks on its own failure.
"""

import os

import keepout

SAMPLES = 6           # frames measured across a window (fewer for a short one)
SHORT_S = 4.0


def _measure(ctx, cache_attr="_face_guard_faces", cap=48):
    """src_t -> face boxes (source fractions) on that exact frame, or None when unmeasurable."""
    if not getattr(ctx, "has_main_video", True):
        return None
    try:
        proxy = ctx.proxy_path()
        workdir = ctx.workdir
    except Exception:  # noqa: BLE001 - no footage here: the guard stands aside
        return None
    if not proxy or not os.path.exists(proxy) or not workdir:
        return None
    cache = getattr(ctx, cache_attr, None)
    if cache is None:
        cache = {}
        try:
            setattr(ctx, cache_attr, cache)
        except Exception:  # noqa: BLE001
            pass

    def measure(src_t):
        import media
        key = round(float(src_t), 2)
        if key in cache:
            return cache[key]
        if len(cache) >= cap:
            return None
        fp = os.path.join(workdir, f"faceguard_{int(round(key * 100))}.jpg")
        try:
            media.frame_at(proxy, key, fp, width=480)
            faces = keepout.detect_faces(fp)
        except Exception:  # noqa: BLE001 - that moment is unmeasured
            faces = None
        cache[key] = faces
        return faces
    return measure


def sample_times(start, end, duration):
    """Source seconds to measure: across [start, end], or the whole video when no window."""
    try:
        dur = float(duration or 0)
    except (TypeError, ValueError):
        dur = 0.0
    a = 0.0 if start is None else max(0.0, float(start))
    b = dur if end is None else float(end)
    if dur > 0:
        b = min(b, max(0.0, dur - 0.05))
    if b <= a:
        return [round(a, 2)]
    n = 3 if b - a <= SHORT_S else SAMPLES
    return [round(a + (b - a) * (i + 0.5) / n, 2) for i in range(n)]


def _box(item):
    """{x, y, w, h} fractions -> (x0, y0, x1, y1)."""
    x, y = float(item["x"]), float(item["y"])
    return (x, y, min(1.0, x + float(item["w"])), min(1.0, y + float(item["h"])))


def covering(box, faces):
    """The first face box this rectangle covers (a real share of the face zone, or the rectangle
    lying mostly on it, keepout's own test for graphics), else None."""
    for f in faces or ():
        if keepout.on_face(box, [keepout.face_zone(f)]):
            return f
    return None


def source_hit(ctx, box, times, measure=None):
    """(src_t, face box) where the source-space rectangle covers a face, else None. None too when
    nothing could be measured."""
    measure = measure or _measure(ctx)
    if measure is None:
        return None
    for t in times:
        faces = measure(t)
        hit = covering(box, faces) if faces else None
        if hit is not None:
            return t, hit
    return None


def program_source_times(edl, start, end, duration):
    """Source seconds under program seconds [start, end] (the kept footage there), or the whole
    video's samples when no window is given."""
    if start is None or end is None:
        return sample_times(None, None, duration)
    try:
        from timeline import Timeline
        tl = Timeline(edl["keep"], edl.get("inserts") or [], edl.get("speed") or [])
        outs = sample_times(start, end, tl.out_duration)
        src = [tl.out_to_src(t) for t in outs]
        return [round(float(t), 2) for t in src if t is not None] or sample_times(None, None, duration)
    except Exception:  # noqa: BLE001 - no timeline: the whole video
        return sample_times(None, None, duration)


MIN_PART = 0.012      # an off-face piece thinner than this (source fraction) is not worth a repaint


def _face_union(box, faces_by_t):
    """Union of the padded face zones this rectangle covers across the sampled frames, or None."""
    zs = []
    for faces in faces_by_t:
        for f in faces or ():
            z = keepout.face_zone(f)
            if keepout.on_face(box, [z]):
                zs.append(z)
    if not zs:
        return None
    return (min(z[0] for z in zs), min(z[1] for z in zs),
            max(z[2] for z in zs), max(z[3] for z in zs))


def _row(item, box, suffix, **extra):
    x0, y0, x1, y1 = box
    row = dict(item, id=f"{item.get('id')}{suffix}" if suffix else item.get("id"),
               x=round(x0, 4), y=round(y0, 4), w=round(x1 - x0, 4), h=round(y1 - y0, 4))
    row.update(extra)
    return row


def split_on_face(item, box, zone):
    """(off-face pieces with the asked fill, the on-face piece) of one erase rectangle.

    The off-face pieces are the rectangle minus the face zone (above, below, left, right of it);
    the on-face piece is their intersection, repainted the face-safe way (inpaint.py ``face``:
    only the mark's own persistent ink, rebuilt from the clean plate of neighbouring frames, so
    an eye, a mouth or skin that moves is never repainted)."""
    x0, y0, x1, y1 = box
    fx0, fy0, fx1, fy1 = (max(x0, zone[0]), max(y0, zone[1]), min(x1, zone[2]), min(y1, zone[3]))
    pieces = [(x0, y0, x1, fy0), (x0, fy1, x1, y1), (x0, fy0, fx0, fy1), (fx1, fy0, x1, fy1)]
    off = [p for p in pieces if p[2] - p[0] >= MIN_PART and p[3] - p[1] >= MIN_PART]
    rows = [_row(item, p, chr(ord("a") + i)) for i, p in enumerate(off)]
    on = None
    if fx1 - fx0 > 0 and fy1 - fy0 > 0:
        on = _row(item, (fx0, fy0, fx1, fy1), "f" if rows else "", fill="text", face=True)
    return rows, on


def erase_split(ctx, items, measure=None):
    """(rows to repaint, faced): every erase rectangle is repainted (#2369). One that lies on a
    face is split: the part off the face is erased as asked, the part on it is repainted the
    face-safe way (``face``: the mark's own ink only, from neighbouring frames). faced rows are
    (item, src_t, face zone) for the report. Nothing is refused."""
    measure = measure or _measure(ctx)
    if measure is None:
        return list(items), []
    out, faced = [], []
    for it in items:
        try:
            box = _box(it)
        except (KeyError, TypeError, ValueError):
            out.append(it)
            continue
        times = sample_times(it.get("start"), it.get("end"), getattr(ctx, "duration", None))
        seen = [(t, measure(t)) for t in times]
        zone = _face_union(box, [f for _t, f in seen])
        if zone is None:
            out.append(it)
            continue
        hit_t = next((t for t, f in seen if f and covering(box, f) is not None), times[0])
        off, on = split_on_face(it, box, zone)
        out.extend(off)
        if on is not None:
            out.append(on)
        faced.append((it, hit_t, zone, off, on))
    return out, faced


def erase_report_line(faced):
    """What was done where a rectangle met a face (a report, never a refusal)."""
    if not faced:
        return ""
    parts = []
    for it, t, _zone, off, on in faced:
        bits = []
        if off:
            bits.append(f"erased as asked off the face ({', '.join(r['id'] for r in off)})")
        if on is not None:
            bits.append(f"on the face [{on['id']}] x={on['x']:g},y={on['y']:g} size "
                        f"{on['w']:g}x{on['h']:g} only the mark's own ink is repainted, from the "
                        "clean picture of neighbouring frames, so the face stays intact")
        parts.append(f"[{it.get('id')}] meets a face at {t:g} s: " + "; ".join(bits))
    return ("FACE-SAFE ERASE: " + " | ".join(parts) + ". look_at the face inside the window to "
            "confirm; if any of the mark still shows on the face, set_frame can crop it or a "
            "small cover can sit on it.")


# Kept for callers of the 14 Nov name.
erase_refusal_line = erase_report_line


def output_hit(ctx, edl, box, start, end):
    """keepout.assess of an output-space rectangle over [start, end] program seconds: the colliding
    seconds and face, or None (no collision, or nothing measured)."""
    try:
        import motion_tools
        W, H = motion_tools._canvas_size(ctx, edl)
        track = keepout.face_track(edl, getattr(ctx, "index", None) or {}, W, H, start, end,
                                   measure=_measure(ctx))
    except Exception:  # noqa: BLE001 - unmeasured: the write goes ahead as before
        return None
    if not track:
        return None
    got = keepout.assess(tuple(box), track)
    return got if got.get("hit") else None


def overlay_refusal(what, when, flag):
    span = f" from {when[0]:.1f} to {when[1]:.1f} s" if when else ""
    return (f"REJECTED: that {what} lies on a person's face{span} (measured on the frames). It "
            "would dim, hide or discolour the person, not the background. Keep the rectangle off "
            "the face (smaller, or beside it), or for a background treatment use a subject-aware "
            "tool (add_subject_effect, set_background) that leaves the people whole. Only when "
            f"the customer asked for exactly this on that face, call again with {flag}=true.")
