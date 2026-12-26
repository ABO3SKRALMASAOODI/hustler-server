"""Renderer glue for EDL.motion: render clips, add inputs, composite.

Each MotionItem renders (worker/motion_engine.py) to a transparent clip
cropped to what it draws, then overlays the program on the FINAL clock at
its z-layer: ``below_captions`` composites before the caption burn (dialogue
stays on top), ``above_captions`` after the text-graphics burn (a designed
moment wins). Both sit under the frame-shift bars, the floating plate, the
native watermark and the end card, so branding is never covered.

``behind_subject`` items are not composited by ``append_graph`` at all: the
renderer hands them to the behind-subject stage (the same split/alphamerge
composite add_text_behind's words use, before the zoom stage), which draws
the clip on the picture with ``overlay_clip`` and lays the measured subject
back over it. One whose mask cannot be used is ``demote``d to an ordinary
above-captions graphic with a logged warning.

Failure policy: a motion item that cannot render degrades to "absent" with
a logged reason recorded on ``LAST_WARNINGS`` rather than failing the whole
render — the user still gets the edit, and the write tool already proved the
composition renders when it was added.

Legibility: before rendering, ``prepare_inputs`` asks the renderer's plate
probe (worker/plate.py) for the program picture at a few moments inside each
item — every cue of the motion-caption track — and hands each composition
its grid as ``MG.plate``, so light type over a bright shirt can raise its own
backing. A probe that fails leaves the item without a plate (rendered exactly
as before).
"""

import math
import os
from contextvars import ContextVar

import casing
import motion_engine
import motion_templates
import plate as plate_mod

LAST_WARNINGS = []
# Per-render collector (renderer._run_render_job installs one). LAST_WARNINGS
# is process-global and cleared by whichever render starts next, so a result
# built from it could report another job's skips.
_WARNING_SINK = ContextVar("motion_warning_sink", default=None)


def collect_warnings(sink):
    """Also record this context's skip reasons into ``sink``; returns the
    token for stop_collecting."""
    return _WARNING_SINK.set(sink)


def stop_collecting(token):
    _WARNING_SINK.reset(token)


def warn(msg):
    """Log one degraded motion item and record it for the render result."""
    print(f"[render] {msg}", flush=True)
    LAST_WARNINGS.append(msg)
    sink = _WARNING_SINK.get()
    if sink is not None:
        sink.append(msg)


def program_items(edl, out_duration):
    out = []
    for item in edl.get("motion") or []:
        s, e = float(item["start"]), min(float(item["end"]), float(out_duration))
        if e - s >= 0.05:
            out.append(dict(item, end=e))
    return out


# Plate moments per item: a short graphic is sampled twice, a long one up to
# PLATE_MAX_PER_ITEM times; a caption cue once at its middle (twice when it
# is long enough to span a camera move).
PLATE_MAX_PER_ITEM = 5
PLATE_EVERY_S = 1.2
PLATE_CUE_SPLIT_S = 1.6


def plate_moments(item):
    """[(program second, composition second)] at which to measure the plate
    under ``item``. Composition seconds are what the page's MG.t reads (a
    windowed fragment's phase included)."""
    s, e = float(item["start"]), float(item["end"])
    if item.get("template") == "caption_motion":
        out = []
        for c in (item.get("params") or {}).get("cues") or []:
            try:
                a, b = float(c["s"]), float(c["e"])
            except (KeyError, TypeError, ValueError):
                continue
            if b - a < 0.04:
                continue
            ts = [(a + b) / 2.0] if b - a < PLATE_CUE_SPLIT_S else \
                [a + 0.3 * (b - a), a + 0.75 * (b - a)]
            out += [(s + x, x) for x in ts if s + x <= e + 1e-6]
        return out
    d = e - s
    if d <= 0:
        return []
    phase = float(item.get("phase_s") or 0.0)
    n = max(2, min(PLATE_MAX_PER_ITEM, int(d / PLATE_EVERY_S) + 1))
    return [(s + d * (i + 0.5) / n, phase + d * (i + 0.5) / n)
            for i in range(n)]


def measure_plates(items, probe):
    """{index in items: MG.plate dict} for the items the probe could
    measure. One probe call for the whole render (moments shared between
    items are measured once); any failure leaves items without a plate."""
    if probe is None or not items:
        return {}
    plan, want = [], {}
    for k, item in enumerate(items):
        try:
            for prog_t, comp_t in plate_moments(item):
                key = round(prog_t, 2)
                want.setdefault(key, None)
                plan.append((k, key, comp_t))
        except Exception:  # noqa: BLE001 — that item goes unmeasured
            continue
    if not want:
        return {}
    keys = sorted(want)
    try:
        grids = probe(keys)
    except Exception as e:  # noqa: BLE001 — fail open: render as before
        print(f"[render] plate probe failed ({str(e)[:160]}) — graphics "
              "keep their default contrast", flush=True)
        return {}
    st = getattr(probe, "stats", None)
    if isinstance(st, dict):
        print(f"[render] plate: {len(keys)} moments ({st.get('cached', 0)} "
              f"cached, {st.get('decoded', 0)} decoded) in "
              f"{st.get('seconds', 0.0):.2f}s", flush=True)
    got = dict(zip(keys, grids or []))
    # the detail grids (plate.Probe.last_details: per-cell luma deviation),
    # aligned with the means; a probe without them gives none
    dets = getattr(probe, "last_details", None)
    detail = dict(zip(keys, dets)) if isinstance(dets, list) and len(dets) == len(keys) else {}
    cols = getattr(probe, "cols", None)
    rows = getattr(probe, "rows", None)
    out = {}
    for k, key, comp_t in plan:
        g = got.get(key)
        if not g or not cols or not rows or len(g) != cols * rows:
            continue
        p = out.setdefault(k, {"c": cols, "r": rows, "s": []})
        row = {"t": round(comp_t, 3), "g": plate_mod.encode_grid(g)}
        d = detail.get(key)
        if d and len(d) == cols * rows:
            row["d"] = plate_mod.encode_detail(d)
            p["dq"] = plate_mod.DETAIL_STEP
        p["s"].append(row)
    return out


# ── the persistent headline band: yielding to other graphics ────────────
# A persistent template (motion_templates.persistent: the headline of a card
# or letterbox layout) holds its band for the program. It HOLDS whenever no
# other graphic occupies that band and swaps on the same frame: it is gone
# on the frame the other's first ink lands (YIELD_OUT_S 0) and back from the
# frame it leaves (a YIELD_IN_S return, never a hole). Judged Oct 2026: with
# a fade out before each landing, a slow return and gaps under 1.2 s kept
# clear, the Jobs band stood EMPTY at 4.2-4.4, 14.09-15.0, 17.79-18.58 and
# 32.34-33.04 s and the headline blinked — "a dropped layer". Only a gap
# shorter than YIELD_MERGE_S (render_qc flags an empty band longer than
# that) stays yielded, and a graphic landing within YIELD_EDGE_S of the
# composition's start or end takes the band from (to) that edge: a headline
# shown for a moment before the hook lands is a flash. Decided at render
# time from the stored footprints, so adding, moving or removing a lockup
# never leaves a stale headline.
YIELD_OUT_S = 0.0
YIELD_IN_S = 0.1
YIELD_MERGE_S = 0.15
YIELD_EDGE_S = 0.6
# Boxes this close (frame fractions) already read as one crowded band.
YIELD_PAD = 0.006


def _band_box(item, W, H):
    """Where an item draws (frame fractions): its fresh footprint, else the
    template's nominal ink estimate, else None (it occupies no band)."""
    import caption_carry
    ar = caption_carry.frame_ar(W, H)
    box = caption_carry.footprint_box(item, ar)
    if box:
        return [float(v) for v in box]
    if item.get("box"):
        # the capture hint bounds what it may draw (an authored page)
        try:
            hint = [float(v) for v in item["box"]]
        except (TypeError, ValueError):
            hint = None
        if hint and len(hint) == 4 and hint[2] > hint[0] and hint[3] > hint[1]:
            return hint
    name = item.get("template")
    if not name or name == "html":
        return None
    return _nominal(item, W, H)


def _nominal(item, W, H):
    """The template's nominal ink estimate (a lockup's grown by the bridge
    lines its reading sets), or None."""
    import caption_carry
    import keepout
    try:
        est = caption_carry.bridged_box(keepout.nominal_ink(
            item.get("template"), motion_templates.spec(item.get("template")),
            item.get("params") or {}, frame=(W, H)), item)
    except Exception:  # noqa: BLE001 — an unknown box occupies nothing
        return None
    return [float(v) for v in est] if est else None


def _ink_lead(item):
    """Seconds into an item (from its start on the program clock) before it
    draws anything: a word-timed item whose first word is revealed on a
    later spoken onset leaves its band empty until then (the Jobs 'liberal
    arts' lockup: 1.17 s), and the headline keeps the band meanwhile. The
    reveal is the page's own (caption_carry.first_reveal: a lockup's rows on
    their onsets or 'at' in reading order, marker_text's words on their
    onsets) on the composition clock, so a windowed piece already
    ``phase_s`` into the composition has that much less to wait. A graphic
    written since the motion track's WINDOW rule starts on its first word,
    so this is ~0 for it; it keeps older EDLs from leaving a hole."""
    import caption_carry
    first = caption_carry.first_reveal(item)
    if first is None:
        return 0.0
    phase = float(item.get("phase_s") or 0.0)
    return max(0.0, first - phase)


def _shares_band(a, b, pad=YIELD_PAD):
    return (min(a[2], b[2]) - max(a[0], b[0]) > -pad
            and min(a[3], b[3]) - max(a[1], b[1]) > -pad)


def yield_windows(item, items, W, H):
    """Composition-second windows [[a, b], ...] in which the persistent
    ``item`` hands its band to the other ``items`` (program-clock motion
    items) whose box meets its own; [] for any other item, or when nothing
    meets it. Windows closer than YIELD_MERGE_S merge; they are clipped to
    the item's span."""
    if not motion_templates.persistent(item):
        return []
    # its band: what it drew (the footprint) and the band it may fill
    boxes = [b for b in (_band_box(item, W, H), _nominal(item, W, H)) if b]
    if not boxes:
        return []
    mine = [min(b[0] for b in boxes), min(b[1] for b in boxes),
            max(b[2] for b in boxes), max(b[3] for b in boxes)]
    s, e = float(item["start"]), float(item["end"])
    phase = float(item.get("phase_s") or 0.0)
    spans = []
    for other in items or []:
        if other is item or other.get("id") == item.get("id") \
                or other.get("_synthetic") \
                or str(other.get("template") or "").startswith("caption") \
                or motion_templates.persistent(other):
            continue
        try:
            a = max(s, float(other["start"]) + _ink_lead(other))
            b = min(e, float(other["end"]))
        except (KeyError, TypeError, ValueError):
            continue
        if b - a < 0.05:
            continue
        box = _band_box(other, W, H)
        # the cover headline (worker/cover.py) is the opening's one reading
        # task wherever it sits: the band hands over to it and returns as it
        # exits
        if (box and _shares_band(mine, box)) or other.get("template") == "cover_headline":
            spans.append([a, b])
    spans.sort()
    merged = []
    for a, b in spans:
        if merged and a - merged[-1][1] < YIELD_MERGE_S:
            merged[-1][1] = max(merged[-1][1], b)
        else:
            merged.append([a, b])
    # a gap at either end of the composition shorter than YIELD_EDGE_S is no
    # restore (a stitched piece's own edges are not the composition's)
    full = float(item.get("full_duration_s") or (e - s))
    if merged and phase <= 1e-6 and merged[0][0] - s < YIELD_EDGE_S:
        merged[0][0] = s
    if merged and phase + (e - s) >= full - 1e-3 and e - merged[-1][1] < YIELD_EDGE_S:
        merged[-1][1] = e
    return [[round(a - s + phase, 3), round(b - s + phase, 3)] for a, b in merged]


def render_pieces(item, fps):
    """``item`` as the clips the engine renders: [item], or — a persistent
    headline or custom HTML held longer than one clip may last
    (motion_engine.MAX_DURATION_S) — consecutive frame-aligned
    pieces on the SAME composition clock (phase_s / full_duration_s, exactly
    like a stitched preview's pieces), so the band never silently drops out
    of a long render."""
    s, e = float(item["start"]), float(item["end"])
    cap = float(motion_engine.MAX_DURATION_S)
    if e - s <= cap or not (motion_templates.persistent(item) or item.get("template") == "html") \
            or item.get("layer") == "behind_subject":
        return [item]
    fps = float(fps or 30.0)
    # two frames of slack: a frame-aligned piece is at most a frame longer
    n = int(math.ceil((e - s) / (cap - 2.0 / fps)))
    step_f = (e - s) * fps / n
    phase = float(item.get("phase_s") or 0.0)
    full = float(item.get("full_duration_s") or (e - s))
    edges = [s] + [s + round(k * step_f) / fps for k in range(1, n)] + [e]
    return [dict(item, start=round(a, 6), end=round(b, 6),
                 phase_s=round(phase + a - s, 6), full_duration_s=full)
            for a, b in zip(edges, edges[1:]) if b - a > 1e-6]


def yields_doc(windows):
    """The MG.yields input for build_document (None when there are none)."""
    if not windows:
        return None
    return {"w": windows, "out": YIELD_OUT_S, "in": YIELD_IN_S}


def headline_visible(item, items, W, H):
    """(seconds the persistent item shows, [[a, b], ...] program windows it
    yields) — for the write tools' report."""
    s, e = float(item["start"]), float(item["end"])
    phase = float(item.get("phase_s") or 0.0)
    wins = [[a + s - phase, b + s - phase]
            for a, b in yield_windows(item, items, W, H)]
    hidden = sum(b - a for a, b in wins)
    return max(0.0, (e - s) - hidden), wins


def prepare_inputs(edl, workdir, W, H, fps, out_duration, args, next_idx,
                   fetch_asset=None, extra_items=None, plate=None, behind_why=None,
                   source_path=None, world=None):
    """Render motion clips and append ffmpeg inputs. Returns (inputs, next_idx)
    with inputs = [(input_index, item, RenderedClip)]. ``extra_items`` are
    renderer-synthesized items (the motion caption track); ``plate`` is the
    renderer's plate probe (worker/plate.Probe) or None. ``behind_why(item)``
    says why a behind_subject item cannot composite behind the subject here
    (None when it can): a hero word that cannot is drawn as its face-safe
    display slam instead (hero_front), decided before anything renders.

    Wave 1 (track 1C, INTERFACES_W1.md §3.3): an item that carries a
    ``composite`` gets what it needs opened here too (its fill, its clip
    region, the ghost pass's stroke-only clip), and every clip an fx item
    names as a ``glyph`` region gets its own inputs for the glyph mask
    (compositor.prepare_composites). ``source_path`` (optional) is the main
    video, for a ``source`` fill. Without composites or glyph references
    nothing here changes: the inputs are exactly today's.

    Wave 3 (devices/INTERFACES_W3.md §4, §6): ``world`` (a world_layer.Ctx
    the renderer lends, or None) lets ``world_layer.augment`` hand a page
    its engine data before it renders and ``world_layer.finish`` turn an
    anchored item's clip into its world-composited clip (and fill video
    slots) before the inputs are opened. Items with neither come back
    untouched: their clips and inputs are exactly today's."""
    LAST_WARNINGS.clear()
    import compositor
    compositor.forget(workdir)
    if world is not None and fetch_asset is not None:
        world.fetch_asset = fetch_asset        # slot sources (Wave 3, 3E)
    items = list(extra_items or []) + program_items(edl, out_duration)
    if behind_why is not None:
        swapped = []
        for item in items:
            if is_hero(item):
                try:
                    why = behind_why(item)
                except Exception as e:  # noqa: BLE001 — never the render
                    why = f"its mask could not be checked ({str(e)[:120]})"
                if why:
                    item = hero_front(item, why)
                    if item is None:
                        continue
            swapped.append(item)
        items = swapped
    if not items:
        return [], next_idx
    import motion_look
    motion_look.attach_series(items)
    plates = measure_plates(items, plate)
    asset_locals = {}
    jobs, kept = [], []
    piece_plates = {}
    for k, item in enumerate(items):
        try:
            for _k, key in motion_templates.asset_params(item["template"], item.get("params") or {}).items():
                if key not in asset_locals and fetch_asset is not None:
                    asset_locals[key] = fetch_asset(key)
            ydoc = yields_doc(yield_windows(item, items, W, H))
            pieces = render_pieces(item, fps)
            if world is not None:
                import world_layer
                fed = [world_layer.augment(part, world) for part in pieces]
            else:
                fed = pieces
            built = [motion_templates.build_job(
                part, W, H, fps, asset_locals, plate=plates.get(k),
                yields=ydoc) for part in fed]
            jobs.extend(built)
            kept.extend(pieces)
            for part in pieces:
                piece_plates[id(part)] = plates.get(k)
        except Exception as e:  # noqa: BLE001 — degrade one item, keep the render
            warn(f"motion '{item.get('id')}' skipped: {str(e)[:200]}")
    if not jobs:
        return [], next_idx
    out_dir = os.path.join(workdir, "motion")
    try:
        clips = motion_engine.render_jobs(jobs, out_dir)
    except motion_engine.MotionRenderError as e:
        # One bad composition must not take the others down: retry singly.
        clips = []
        for job in jobs:
            try:
                clips.append(motion_engine.render_jobs([job], out_dir)[0])
            except motion_engine.MotionRenderError as e1:
                warn(f"{job.label} skipped: {str(e1)[:200]}")
                clips.append(None)
        if all(c is None for c in clips):
            print(f"[render] motion layer unavailable: {e}", flush=True)
    if world is not None:
        import world_layer
        kept, clips = world_layer.finish(kept, clips, world, warn=warn)
    inputs = []
    for item, clip in zip(kept, clips):
        if clip is None or clip.empty:
            continue
        args += ["-i", clip.path]
        inputs.append((next_idx, _with_look(edl, item), clip))
        next_idx += 1
    if compositor.needed(edl, [it for _i, it, _c in inputs]):
        n_args = len(args)
        try:
            inputs, next_idx = compositor.prepare_composites(
                edl, inputs, workdir=workdir, W=W, H=H, fps=fps, args=args,
                next_idx=next_idx, fetch_asset=fetch_asset,
                plates=piece_plates, source_path=source_path)
        except Exception as e:  # noqa: BLE001 — degrade, never fail
            # the inputs it may have opened go with it: indices stay aligned
            del args[n_args:]
            print(f"[render] composites not prepared ({str(e)[:200]}); "
                  "graphics drawn plain", flush=True)
    return inputs, next_idx


# Motion templates that ARE the picture for their window (full-frame b-roll,
# Wave 2 2D): they take the Look the footage around them has, as a
# full-frame cutaway overlay does (renderer.cutaway_look_chain).
FULL_FRAME_CUTAWAYS = frozenset(("still_motion",))


def _with_look(edl, item):
    """``item`` with ``_look`` (filters on its own clock) when it is a
    full-frame cutaway and the edit has a Look or a grade window over it:
    a B&W section, a mono -> colour drop, the grade, grain and vignette
    reach the archive still too (the run report's defect 4, which W1 fixed
    for overlays, on Wave 2's moving stills). Unchanged otherwise."""
    if item.get("template") not in FULL_FRAME_CUTAWAYS:
        return item
    try:
        import renderer
        s = float(item["start"]) - float(item.get("phase_s") or 0.0)
        look = renderer.cutaway_look_chain(
            edl, s, float(item.get("full_duration_s") or (
                float(item["end"]) - float(item["start"]))))
    except Exception as e:  # noqa: BLE001 — the still stays as drawn
        print(f"[render] motion '{item.get('id')}': look not shared "
              f"({str(e)[:120]})", flush=True)
        return item
    return dict(item, _look=list(look)) if look else item


def overlay_clip(parts, vlabel, idx, item, clip, fps, tag, plan=None):
    """Overlay one rendered clip on [vlabel] inside its program window;
    returns the new label.

    An item that carries a ``composite`` (track 1C, INTERFACES_W1.md §3.3:
    blend, opacity, fill, field, clip region) is laid by
    ``compositor.emit`` on exactly the frames below; ``plan`` (the render's
    fxgraph plan, or None) lends it the render's masks (a face or card clip
    region). An item without one takes the filters below, byte for byte."""
    if isinstance(item.get("composite"), dict) \
            and not getattr(plan, "no_composites", False):
        import compositor
        try:
            return compositor.emit(parts, vlabel, idx, item, clip, fps, tag,
                                   plan=plan)
        except Exception as err:  # noqa: BLE001 — degrade, never fail
            # emit appended nothing: the plain graphic below instead
            print(f"[render] motion '{item.get('id')}': composite not "
                  f"built ({str(err)[:200]}); drawn as the plain graphic",
                  flush=True)
    s, e = float(item["start"]), float(item["end"])
    # Hold the clip's last frame for a couple of frames: framesync can
    # quantize a fractional program clock a frame past the clip's EOF.
    if item.get("_look"):
        # a full-frame cutaway graded like the picture (its alpha kept: a
        # fade in or out still dissolves); the look runs on the clip's own
        # clock (t = 0 at its start), as for overlays
        k = item.get("phase_s") or 0.0
        parts.append(f"[{idx}:v]setpts=PTS-STARTPTS,format=rgba,"
                     f"tpad=stop_mode=clone:stop_duration={2.0 / max(fps, 1):.4f}"
                     + (f",setpts=PTS+{float(k):.4f}/TB" if k else "")
                     + f",split=2[{tag}k0][{tag}k1]")
        parts.append(f"[{tag}k0]format=yuv420p,{','.join(item['_look'])},"
                     f"format=rgba[{tag}k2]")
        parts.append(f"[{tag}k1]alphaextract[{tag}k3]")
        parts.append(f"[{tag}k2][{tag}k3]alphamerge,setpts=PTS-STARTPTS,"
                     f"setpts=PTS+{s:.4f}/TB[{tag}c]")
    else:
        parts.append(f"[{idx}:v]setpts=PTS-STARTPTS,format=rgba,"
                     f"tpad=stop_mode=clone:stop_duration={2.0 / max(fps, 1):.4f},"
                     f"setpts=PTS+{s:.4f}/TB[{tag}c]")
    parts.append(f"[{vlabel}][{tag}c]overlay=x={clip.x}:y={clip.y}:eof_action=pass"
                 f":format=auto:enable='gte(t,{s:.4f})*lt(t,{e:.4f})'[{tag}o]")
    return f"{tag}o"


def _caption_track(item):
    return bool(item.get("_synthetic")) or str(item.get("id") or "") \
        .startswith("__captions_") or item.get("template") == "caption_motion"


def append_graph(parts, vlabel, inputs, layer, fps, plan=None):
    """Composite this layer's clips over [vlabel]; returns the new label.
    ``plan``: the render's fxgraph plan, handed to overlay_clip for
    composite items (track 1C)."""
    j = 0
    # The motion caption track lives on the below_captions layer too; it is
    # laid LAST there, over every other graphic of that layer, as libass
    # captions burn over them (Oct 11 run, s03: a full-frame photo on
    # below_captions hid the captions for 4.4 s while every audit said the
    # words were shown). A layer without the track keeps its order.
    seq = list(inputs or [])
    if layer == "below_captions":
        seq = ([x for x in seq if not _caption_track(x[1])]
               + [x for x in seq if _caption_track(x[1])])
    for idx, item, clip in seq:
        if (item.get("layer") or "above_captions") != layer:
            continue
        # the plan only when the renderer passes one: the call keeps its
        # legacy shape for wrappers of overlay_clip (refbench's ink capture)
        kw = {"plan": plan} if plan is not None else {}
        vlabel = overlay_clip(parts, vlabel, idx, item, clip, fps,
                              f"mg{layer[0]}{j}", **kw)
        j += 1
    return vlabel


def composite_behind(parts, vlabel, mask_label, j, *, fps, motion=None,
                     ass_path=None, fonts_dir=None, plan=None):
    """One behind-the-subject composite (round 60), exactly the filters
    renderer.build_filtergraph emits inline today: the words (an ASS file)
    or a motion graphic (``motion`` = (input idx, item, clip)) drawn on one
    copy of the picture, the subject lifted off the other copy by the gray
    ``mask_label`` and laid back over them. Returns the new label.

    Wave 1 seam (INTERFACES_W1.md §3.3 and §6): track 1A switches the
    renderer's behind loop to call this (its mask chain becomes the program
    matte; a ``composite.stage == "screen"`` item is composited after the
    camera with the screen-space matte); track 1C owns this body for items
    whose ``composite`` is set (blend, ghost pass, fill). For an item with
    ``composite`` None it must stay byte-identical to these strings.

    A composite graphic is drawn by overlay_clip's composite path; its
    ghost pass (compositor.emit_ghost: the stroke-only clip kept where the
    subject covers the letters) is laid over the result through a split of
    the same mask."""
    if motion and isinstance(motion[1].get("composite"), dict) \
            and not getattr(plan, "no_composites", False):
        import compositor
        m_idx, m_item, m_clip = motion
        side = getattr(m_clip, "composite", None)
        ghost = bool(side is not None and side.stroke and side.ghost)
        parts.append(f"[{vlabel}]split[bhb{j}][bhf{j}]")
        kw = {"plan": plan} if plan is not None else {}
        bht = overlay_clip(parts, f"bhb{j}", m_idx, m_item, m_clip, fps,
                           f"mgs{j}", **kw)
        mlab = mask_label
        if ghost:
            parts.append(f"[{mask_label}]split[bhm{j}s][bhm{j}g]")
            mlab = f"bhm{j}s"
        parts.append(f"[bhf{j}][{mlab}]alphamerge[bhfa{j}]")
        parts.append(f"[{bht}][bhfa{j}]overlay=0:0:format=auto"
                     f":eof_action=pass[vbh{j}]")
        if ghost:
            return compositor.emit_ghost(parts, f"vbh{j}", f"bhm{j}g",
                                         m_item, m_clip, fps, j)
        return f"vbh{j}"
    parts.append(f"[{vlabel}]split[bhb{j}][bhf{j}]")
    if motion:
        m_idx, m_item, m_clip = motion
        bht = overlay_clip(parts, f"bhb{j}", m_idx, m_item, m_clip, fps,
                           f"mgs{j}")
    else:
        parts.append(f"[bhb{j}]subtitles=filename='{ass_path}'"
                     f":fontsdir='{fonts_dir}'[bht{j}]")
        bht = f"bht{j}"
    parts.append(f"[bhf{j}][{mask_label}]alphamerge[bhfa{j}]")
    parts.append(f"[{bht}][bhfa{j}]overlay=0:0:format=auto"
                 f":eof_action=pass[vbh{j}]")
    return f"vbh{j}"


def demote(item, why):
    """A behind_subject item drawn as an ordinary above-captions graphic.

    The words-behind contract, applied to graphics: losing the depth is a
    disappointment, losing the graphic (or the render) is a broken product.
    A hero word (is_hero) is the exception: its clip was drawn as the giant
    word at head height, so above the picture it would cover the face —
    it is not drawn (None). The renderer swaps a hero it can tell will not
    composite for its face-safe display slam BEFORE drawing it
    (prepare_inputs' behind_why, hero_front — the renderer's check fetches
    the mask itself), so this is a last guard."""
    if is_hero(item):
        warn(f"hero word '{item.get('id')}' not drawn: it cannot sit behind the "
             f"subject ({why}), and drawn above the picture it would cover the face")
        return None
    msg = (f"motion '{item.get('id')}' rendered above the picture instead of "
           f"behind the subject: {why}")
    print(f"[render] {msg}", flush=True)
    LAST_WARNINGS.append(msg)
    return dict(item, layer="above_captions", behind=None)


def demote_behind(inputs, why):
    """``inputs`` with every behind_subject item demoted (a render path
    that has no behind-subject stage, e.g. a canvas program); a hero clip
    that cannot be demoted safely is left out (demote)."""
    out = []
    for idx, item, clip in inputs or []:
        if item.get("layer") == "behind_subject":
            item = demote(item, why)
            if item is None:
                continue
        out.append((idx, item, clip))
    return out


# ── the hero tier off its subject (word_slam tier='hero') ─────────────────
# A hero word is set up to 30% of the frame height at head height so the
# speaker's head crosses it. Drawn above the picture it would sit across
# the face — the owner's top complaint — so wherever the render cannot
# composite it behind the subject it becomes the face-safe display slam its
# write measured (SubjectMatte.fallback), or is not drawn at all.

def is_hero(item):
    """A behind_subject word_slam in the hero tier."""
    return (isinstance(item, dict) and item.get("layer") == "behind_subject"
            and str((item.get("params") or {}).get("tier") or "") == "hero")


def hero_front(item, why):
    """``item`` (a hero, is_hero) as the display slam above the picture at
    the face-safe placement its write stored, or None (not drawn) when it
    has none."""
    fb = (item.get("behind") or {}).get("fallback")
    if isinstance(fb, dict) and fb:
        place = {k: fb[k] for k in ("x", "y", "width") if k in fb}
        warn(f"hero word '{item.get('id')}' drawn as a display slam above the picture, "
             f"clear of the face, instead of behind the subject: {why}")
        return dict(item, layer="above_captions", behind=None,
                    params=dict(item.get("params") or {}, tier="display", **place))
    warn(f"hero word '{item.get('id')}' not drawn: it cannot sit behind the subject "
         f"({why}) and has no face-safe placement stored (set_motion_graphic re-measures it)")
    return None


def behind_why(edl, tl, item, geom_now=None):
    """Why the behind_subject ``item`` cannot composite behind the subject
    in this program (None when it can, the mask download aside).

    Its stored mask clip serves while it fits — one continuous 1x clip of
    its source span in the framing it was measured in
    (matte_track.stored_mask_why, the Wave 0 rules). Where it does not (a
    follow crop, a cut, a ramp, a card, a new framing) and for an item that
    names the program matte, the PROGRAM matte serves it (Wave 1, track 1A:
    the person matte carried through the picture's own chain), so with the
    program matte on only "no main footage under the window" refuses here.
    Whether that matte is measured yet is the render's question: a render
    without it draws the item's face-safe fallback and says so."""
    import matte_track
    why = matte_track.stored_mask_why(edl, tl, item, geom_now)
    if why is None or not matte_track.live() or not item.get("behind"):
        return why
    try:
        s, e = float(item["start"]), float(item["end"])
    except (KeyError, TypeError, ValueError):
        return why
    if not matte_track.program_to_source(tl, s, e):
        return "its footage is no longer in the edit"
    return None


def caption_mute_spans(edl):
    """Program windows of the motion items with an explicit
    mute_captions=true. No caption path mutes them as a whole any more
    (round 6, every heard word reaches the screen once): the caption plan
    (worker/caption_carry.py) hides just the words a graphic shows and mutes
    others only where no band is clear of it, naming them."""
    return [[float(item["start"]), float(item["end"])]
            for item in edl.get("motion") or []
            if item.get("mute_captions") is True]


# ── footprints for caption placement ─────────────────────────────────────
# The caption plan (worker/caption_carry.py) places the captions a graphic
# does not show in a band clear of the box it draws: its stored footprint
# (MotionItem.footprint). add/set_motion_graphic write it — measured where a
# browser runs, ESTIMATED from the template on the browserless agent, MCP
# and shorts lanes. Before the renderer builds its captions it measures,
# once per composition per process, every item that has none, one measured
# at another frame shape, or only an estimate (the render lane has the
# browser), so what burns is placed against the real box.
_FOOTPRINT_CACHE = {}
_FOOTPRINT_CACHE_MAX = 256


def probe_times(span):
    """Item-local seconds the write-time probe (and this fill) samples."""
    return [round(span * f, 3) for f in (0.12, 0.35, 0.6, 0.9)]


def caption_box(report, times):
    """The box captions keep clear of, from one probe report: its settled
    COVER box (motion_engine.COVER_ALPHA — type, plates and the dense core of
    a scrim; keepout.cover_box). A composition with nothing that dense (a
    light leak, a soft glow) draws nothing a caption could collide with:
    None. An older report falls back to its ink, then its visible boxes."""
    import keepout
    box = keepout.cover_box(report, times)
    return [round(float(v), 4) for v in box] if box else None


def fill_footprints(edl, W, H, fps=30.0, index=None, tl=None):
    """Measure the footprint box of every motion item that matters to the
    caption plan and has none, has one measured at another frame shape, or
    has only an estimate (in place; returns ``edl``). Only transcript
    captions use it — mute_captions=true items included: they no longer hide
    a whole window, so the captions they do not show are placed against
    their real box too. Face zones the keep-out stored at this frame shape
    are kept. A probe that cannot run leaves an estimate in place and an
    item without a box (a stale one is dropped): the plan then keeps the old
    behaviour for it (a graphic that says the line is assumed to sit on the
    captions).

    With the program's ``index`` and Timeline ``tl``, every whole word-timed
    item (a lockup, marker_text) is first timed to the speech it shows
    (caption_carry.attach_readings: its words land on their spoken onsets;
    an old stored reading's bridge lines are dropped), so it is measured and
    rendered as it will read; a stored box measured under another reading
    is measured again. A run of parallel slams gets its series first
    (motion_look.attach_series)."""
    import caption_carry
    import motion_look
    casing.speak(index)
    # a parallel run's members share one size (word_slam series); a member
    # whose series changed since its box was stored (a sibling removed or
    # moved by another tool) is measured again
    series_was = {id(m): m.get("series") for m in edl.get("motion") or [] if isinstance(m, dict)}
    motion_look.attach_series(edl.get("motion") or [])
    for m in edl.get("motion") or []:
        if isinstance(m, dict) and m.get("series") != series_was.get(id(m)) \
                and isinstance(m.get("footprint"), dict) and not m["footprint"].get("estimated"):
            m["footprint"] = dict(m["footprint"], estimated=True)
    if index is not None and tl is not None:
        before = {m.get("id"): m.get("reading") for m in edl.get("motion") or []
                  if isinstance(m, dict)}
        caption_carry.attach_readings(edl, index, tl)
        for m in edl.get("motion") or []:
            if isinstance(m, dict) and m.get("reading") != before.get(m.get("id")) \
                    and isinstance(m.get("footprint"), dict) \
                    and not m["footprint"].get("estimated"):
                # the lockup grew or shrank: its box is measured again
                m["footprint"] = dict(m["footprint"], estimated=True)
        # Wave 2 (typeset): lockups solved per canvas see the faces of THIS
        # canvas (another aspect, a reframe, a batch-written item)
        try:
            from typeset import layoutdoc
            layoutdoc.refresh_faces(edl, index, W, H, fps)
        except Exception:  # noqa: BLE001 — stored zones (or the prior) stand
            pass
    caps = edl.get("captions")
    if not (isinstance(caps, dict) and caps.get("mode") == "from_transcript"):
        return edl
    ar = caption_carry.frame_ar(W, H)
    todo = [m for m in edl.get("motion") or []
            if isinstance(m, dict) and not m.get("_synthetic")
            and not (caption_carry.footprint_box(m, ar) and not caption_carry.estimated(m))
            and not m.get("phase_s")
            and float(m.get("end", 0)) - float(m.get("start", 0)) >= 0.05]
    if not todo:
        return edl
    faces = {}
    for m in todo:
        faces[id(m)] = (caption_carry.footprint_faces(m, ar),
                        (m.get("footprint") or {}).get("geo"))
        if not caption_carry.footprint_fresh(m, ar):
            # measured at another frame shape: no evidence here
            m.pop("footprint", None)
    # The design canvas at the frame's aspect: fractions do not depend on
    # the pixel size, so previews and finals share one measurement.
    w = 1080
    h = max(2, int(round(w * float(H) / max(float(W), 1.0))))

    def store(m, box):
        if box:
            zones, geo = faces.get(id(m)) or ([], None)
            m["footprint"] = caption_carry.make_footprint(box, W, H, zones, geo=geo)
        else:
            m.pop("footprint", None)      # nothing dense: nothing to keep clear of
    jobs, times, keys, pending = [], [], [], []
    for m in todo:
        try:
            job = motion_templates.build_job(m, w, h, fps)
        except Exception as e:  # noqa: BLE001 — that item stays unmeasured
            print(f"[render] caption box for motion '{m.get('id')}' skipped: "
                  f"{str(e)[:120]}", flush=True)
            continue
        span = float(m["end"]) - float(m["start"])
        key = (job.key(), tuple(probe_times(span)))
        if key in _FOOTPRINT_CACHE:
            store(m, _FOOTPRINT_CACHE[key])
            continue
        jobs.append(job)
        times.append(probe_times(span))
        keys.append(key)
        pending.append(m)
    if not jobs:
        return edl
    try:
        reports = motion_engine.probe(jobs, times)
    except Exception as e:  # noqa: BLE001 — fail open: estimates / old behaviour
        print(f"[render] caption boxes unmeasured ({str(e)[:160]})", flush=True)
        return edl
    for m, key, ts, rep in zip(pending, keys, times, reports):
        if rep.get("errors"):
            continue                      # the render reports its own error
        box = caption_box(rep, ts)
        if len(_FOOTPRINT_CACHE) >= _FOOTPRINT_CACHE_MAX:
            _FOOTPRINT_CACHE.clear()
        _FOOTPRINT_CACHE[key] = box
        store(m, box)
    return edl
