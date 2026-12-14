"""Department ``rhythm``: track 1D's verbs (INTERFACES_W1.md §4).

Punctuation that lands on the speech (or a track the user supplied):
1–N-frame accents, frame-exact strobes, and per-cut junction devices.

Every verb SOLVES its arguments into apply_edit_batch operations — fx items
of type ``accent`` / ``strobe`` / ``junction`` (and, for
``kind='matte_flash'``, a ``subject`` fill: 1B's type) — and commits them
through ``tools_ext._write.commit`` (edit_batch.apply_batch), so a verb and
a stale MCP client's apply_edit_batch validate the same items identically.
Every item carries its device card id and, when a moment earned it, its
``bind`` (the intent a re-solve recomputes it from: ROADMAP A4).

Owner rules held here: no verb adds music, a sound or a zoom; moments come
from the speaker's prosody grid or the beat grid of a track the USER put in
the edit, never from music chosen for the purpose. Flash safety informs a
verb, never thins or refuses it (p5968, 19 Nov 2026): what the editor writes
is kept, and past 3 full-frame flashes a second the result says so and the
export is marked ``contains_flashing`` (``flash_safety.notice``).

Its skill is ``skills/punctuation.md``; it documents every verb AND the
exact apply_edit_batch operations that write and remove the same items (the
stale-client path).
"""

import math

DEPARTMENT = "rhythm"

# Pinned verb names (INTERFACES_W1.md §4). Renaming one is a round-lead
# change: 1F's planner, the skills and the refbench agent cases name them.
VERBS = ("add_accent", "add_strobe", "set_junction", "remove_punctuation")

ACCENT_KINDS = ("negative", "white_hit", "colour_hit", "threshold",
                "posterize", "mono", "mirror", "hue_step", "rgb_slice",
                "box_invert")
MOMENTS = ("stress", "word", "phrase_end", "cut", "beat", "downbeat",
           "onset")
DENSITIES = ("sparse", "pulse", "accelerate", "8ths", "16ths")
# per kind: (frames at peak, decay frames)
ACCENT_SHAPE = {"white_hit": (1, 5), "colour_hit": (2, 2),
                "negative": (1, 0), "box_invert": (2, 0),
                "rgb_slice": (2, 0), "hue_step": (2, 0)}
# junction style -> device card
JUNCTION_CARDS = {
    "dissolve": "junction_dissolve", "fade_black": "junction_xfade",
    "slide": "junction_xfade", "fadegrays": "junction_xfade",
    "pixelize": "junction_xfade", "radial": "junction_xfade",
    "slices": "junction_xfade", "slide_left": "junction_xfade",
    "slide_right": "junction_xfade", "film_strip": "junction_xfade",
    "fade_black": "junction_xfade", "wipe_left": "junction_wipe",
    "wipe_right": "junction_wipe", "wipe_up": "junction_wipe",
    "wipe_down": "junction_wipe", "iris": "junction_iris",
    "columns": "junction_columns", "staircase": "junction_staircase",
    "box_steps": "junction_box_steps", "bands": "junction_bands",
    "letter_window": "junction_letter_window",
    "matte_cut": "junction_matte_cut",
    "double_exposure": "junction_double_exposure",
    "pixel_stretch": "junction_pixel_stretch",
    "hit_flash": "junction_hit_flash", "whip_up": "junction_whip",
    "whip_down": "junction_whip", "zoom_blur": "junction_zoom_blur",
    "radial_blur": "junction_zoom_blur", "datamosh": "junction_datamosh"}
# style -> default window (seconds); the cards' params agree
JUNCTION_DURATION = {"dissolve": 0.5, "slide": 0.7, "slide_left": 0.8,
                     "slide_right": 0.8, "film_strip": 1.0, "fade_black": 0.8,
                     "iris": 0.4, "columns": 0.5,
                     "staircase": 0.5, "box_steps": 0.8, "bands": 0.5,
                     "letter_window": 0.8, "matte_cut": 0.5,
                     "double_exposure": 0.6, "pixel_stretch": 0.4,
                     "hit_flash": 0.4, "whip_up": 0.4, "whip_down": 0.4,
                     "zoom_blur": 0.5, "radial_blur": 0.5, "datamosh": 1.0}
PUNCTUATION_TYPES = ("accent", "strobe", "junction")
# Minimum gap between automatic accents (sparse) and between any two.
SPARSE_GAP_S = 2.0
MIN_GAP_F = 3


def _r(msg):
    return f"REJECTED: {msg}"


# ── shared context ───────────────────────────────────────────────────────

def _edl(ctx):
    return dict(ctx.latest_edl()["json"])


def _timeline(edl):
    from timeline import Timeline
    return Timeline(edl.get("keep") or [], edl.get("inserts") or [],
                    edl.get("speed") or [])


def _fps(ctx, edl):
    """The final program rate (renderer: the source rate capped at 60)."""
    v = ((getattr(ctx, "index", None) or {}).get("video") or {})
    fps = v.get("fps") or ((edl.get("canvas") or {}).get("fps")) or 30.0
    try:
        fps = float(fps)
    except (TypeError, ValueError):
        fps = 30.0
    return max(1.0, min(60.0, fps))


def _frame(t, fps):
    import fxprims
    return fxprims.frame_at(t, fps)


def _t(frame, fps):
    return round(frame / round(float(fps), 3), 2)


def _supported(fx_type):
    """None when the render executor can draw ``fx:<type>`` (or cannot be
    asked), else a refusal line."""
    try:
        import remote
        ok = remote.executor_supports(f"fx:{fx_type}")
    except Exception:  # noqa: BLE001
        ok = None
    if ok is False:
        return _r(f"the render service does not draw {fx_type} items yet "
                  "(it is still on an older version); nothing was written. "
                  "Try again after the render service updates.")
    return None


def _new_id(edl, prefix, taken):
    have = {i.get("id") for i in edl.get("fx") or []} | taken
    n = 1
    while f"{prefix}{n}" in have:
        n += 1
    taken.add(f"{prefix}{n}")
    return f"{prefix}{n}"


def _flash_note(ctx, edl, new_items, replaced=()):
    """'; <how fast the film flashes>' when the edit with ``new_items``
    passes the photosensitivity limit, else ''. Information only: every
    placement the editor writes is kept. The verbs used to thin to 3
    full-frame flashes a second, or refuse a strobe, unless a word rule
    found "strobe" or "flash" in this one message (p5968, 19 Nov 2026: a
    paying user's strobes went; a request in another language or in an
    earlier message never opted in). The editor reads the whole
    conversation."""
    import flash_safety
    rest = [i for i in edl.get("fx") or []
            if not (isinstance(i, dict) and i.get("id") in set(replaced))]
    line = flash_safety.notice(dict(edl, fx=rest + list(new_items)),
                               getattr(ctx, "index", None) or {})
    return f"; {line}" if line else ""


# ── moments ──────────────────────────────────────────────────────────────

def _speech_moments(ctx, tl, kind):
    """[(program t, strength, bind)] for word / stress / phrase_end."""
    import prosody_grid
    words = list((getattr(ctx, "index", None) or {}).get("words") or [])
    if not words:
        return None
    perception = None
    try:
        import agent_tools
        perception = agent_tools._get_perception(ctx)
    except Exception:  # noqa: BLE001 — duration-only stress then
        perception = None
    rmap = prosody_grid.build(words, perception)
    starts = {}
    for i, w in enumerate(words):
        try:
            starts.setdefault(round(float(w["t0"]), 4), i)
            starts.setdefault(("end", round(float(w["t1"]), 4)), i)
        except (KeyError, TypeError, ValueError):
            continue
    out = []
    for o in rmap.get("onsets") or []:
        if o.get("cls") != kind:
            continue
        src = float(o["t"])
        if kind == "phrase_end":
            i = starts.get(("end", round(src, 4)))
            t = tl.src_to_out(src - 1e-4)
            t = None if t is None else t + 1e-4
        else:
            i = starts.get(round(src, 4))
            t = tl.src_to_out(src)
        if t is None or i is None:
            continue
        out.append((float(t), float(o.get("strength") or 0.5),
                    {"on": kind, "ref": int(i), "rhythm": "speech"}))
    return out


def _music_moments(ctx, edl, tl, kind):
    """[(program t, strength, bind)] from the beat grid of a track the user
    put in the edit, or (None, reason)."""
    import rhythm_types
    music = [m for m in edl.get("music") or [] if isinstance(m, dict)
             and m.get("storage_key") and not m.get("muted")]
    if not music:
        return None, ("on='%s' needs the beat grid of a track the user "
                      "supplied, and this edit has no music. Talking heads: "
                      "use on='stress' (the speaker's own rhythm). Never add "
                      "music to get a clock." % kind)
    item = music[0]
    try:
        import agent_tools
        import perception as perception_mod
        p = ctx._asset_perception.get(item["storage_key"])
        if p is None:
            asset = ctx.db.run(agent_tools.dbx.asset_by_key, ctx.project_id,
                               item["storage_key"])
            p = perception_mod.get_or_compute_for_asset(
                ctx.db, agent_tools.dbx, asset,
                agent_tools._asset_local_path(ctx, asset))
            ctx._asset_perception[item["storage_key"]] = p
    except Exception as e:  # noqa: BLE001
        return None, f"the track's beat grid could not be read ({str(e)[:120]})"
    rmap = rhythm_types.from_beat_grid(p, ref={"music_id": item.get("id")})
    prog = rhythm_types.to_program(rmap, tl, item)
    out = []
    if kind in ("beat", "downbeat"):
        seq = prog.get("beats" if kind == "beat" else "downbeats") or []
        out = [(float(t), 1.0 if kind == "downbeat" else 0.7,
                {"on": kind, "ref": i, "rhythm": item.get("id")})
               for i, t in enumerate(seq)]
    else:
        out = [(float(o["t"]), float(o.get("strength") or 0.5),
                {"on": "onset", "ref": i, "rhythm": item.get("id")})
               for i, o in enumerate(prog.get("onsets") or [])]
    if not out:
        return None, "the user's track has no clear pulse to land on"
    return out, None


def _cut_moments(edl, tl, baked=()):
    """``baked``: indexed shot starts. A split on one of them is a cut the
    upload already carries, not an organizational split."""
    import timeline
    out = []
    blocks = timeline.program_blocks(edl)
    for a, b in zip(blocks, blocks[1:]):
        if a.get("kind") == b.get("kind") == "footage" and \
                abs(float(b["src_start"]) - float(a["src_end"])) < 1e-3 and \
                not any(abs(float(b["src_start"]) - c) < 1e-2 for c in baked):
            continue                         # a split, not a cut
        t = float(a["out_end"])
        ref = float(b["src_start"]) if b.get("kind") == "footage" else t
        on = "cut" if b.get("kind") == "footage" else "time"
        out.append((t, 1.0, {"on": on, "ref": ref}))
    return out


def _overlay_seams(edl, total=None):
    """Where a cutaway (an overlay) comes in or goes out: a change of picture
    the programme's blocks do not carry. A one-span talking head with its
    B-roll laid as overlays has every picture change here (p6395, p6522:
    'this program has no cut to decorate' four days running).

    [(t, 1.0, {"on": "overlay", "ref": id, "side": "entrance"|"exit"})]. The
    full-frame cutaways when there are any, else every free overlay. Where
    one cutaway ends as the next begins, the seam is the later one's
    entrance (drawn over the earlier one), so the dissolve goes picture to
    picture and never flashes the speaker between them."""
    ovs = [o for o in edl.get("overlays") or []
           if isinstance(o, dict) and o.get("id") and not o.get("screen")
           and o.get("start") is not None and o.get("duration_s")]
    full = [o for o in ovs if o.get("fit") in ("cover", "picture")]
    ovs = full or ovs
    out = []
    for o in ovs:
        a = float(o["start"])
        b = a + float(o["duration_s"])
        if a > 0.05:
            out.append((round(a, 3), 1.0,
                        {"on": "overlay", "ref": o["id"], "side": "entrance"}))
        if total is not None and b >= float(total) - 0.05:
            continue
        if any(p is not o and abs(float(p["start"]) - b) <= 0.05
               for p in ovs):
            continue            # the next cutaway's entrance is this seam
        out.append((round(b, 3), 1.0,
                    {"on": "overlay", "ref": o["id"], "side": "exit"}))
    return sorted(out, key=lambda m: m[0])


# An overlay comes in and goes out by a fade or a slide (OverlayItem); a
# junction style is drawn on an overlay's seam as the nearest of those.
_OVERLAY_SLIDES = {"left": "slide_left", "right": "slide_right",
                   "up": "slide_up", "slide_left": "slide_left",
                   "slide_right": "slide_right", "slide_up": "slide_up"}


def _overlay_motion(style, direction):
    """(entrance/exit value, note or '') for a junction style on an overlay
    seam."""
    if style in ("slide", "slide_left", "slide_right"):
        d = str(direction or (style.split("_", 1)[1] if "_" in style
                              else "left")).strip().lower()
        if d in _OVERLAY_SLIDES:
            return _OVERLAY_SLIDES[d], ""
        return "slide_up", (f"a {d} slide on a cutaway is drawn as slide_up "
                            "(a cutaway slides left, right or up)")
    if style in ("dissolve", "fade_black", "fadegrays", "double_exposure"):
        return "fade", ""
    return "fade", (f"{style} needs a cut in the programme; on a cutaway's "
                    "seam it is drawn as the cutaway's dissolve")


def _overlay_seam_ops(edl, seams, style, direction, d):
    """apply_edit_batch operations laying ``style`` on the overlay seams,
    and the notes saying what was drawn. Abutting cutaways: the earlier one
    stays opaque to its end, so the later one dissolves over picture."""
    value, note = _overlay_motion(style, direction)
    by_id = {o.get("id"): o for o in edl.get("overlays") or []
             if isinstance(o, dict)}
    patch = {}
    for _t, _s, bind in seams:
        o = by_id.get(bind["ref"])
        if o is None:
            continue
        row = patch.setdefault(o["id"], {"id": o["id"]})
        row[bind["side"]] = value
        row["transition_s"] = round(d, 3)
        if bind["side"] == "entrance":
            end_t = float(o["start"])
            for p in by_id.values():
                if p is o or p.get("exit") is None or p.get("screen"):
                    continue
                if abs(float(p.get("start") or 0) + float(
                        p.get("duration_s") or 0) - end_t) <= 0.05:
                    patch.setdefault(p["id"], {"id": p["id"]})["exit"] = None
    ops, changed = [], []
    for oid, row in patch.items():
        o = by_id[oid]
        if all(o.get(k) == v for k, v in row.items()):
            continue
        ops.append({"action": "upsert", "layer": "overlays", "id": oid,
                    "value": row})
        changed.append(oid)
    return ops, changed, note


def _subdivide(beats, n):
    """Every 1/n of the beat grid (8ths: n=2, 16ths: n=4)."""
    out = []
    for (a, sa, ba), (b, _sb, _bb) in zip(beats, beats[1:]):
        for k in range(n):
            out.append((a + (b - a) * k / n, sa if k == 0 else 0.5,
                        dict(ba, offset_f=0) if k == 0 else
                        {"on": "time", "ref": round(a + (b - a) * k / n, 3)}))
    return out


def _shape(moments, density, count, fps, end_t):
    """Pick moments by density. ``moments`` are (t, strength, bind) sorted
    by time inside the window."""
    if not moments:
        return []
    min_gap = MIN_GAP_F / fps
    if density in ("8ths", "16ths", "pulse"):
        out, last = [], -1e9
        gap = 0.5 if density == "pulse" else min_gap
        for m in moments:
            if m[0] - last >= gap - 1e-6:
                out.append(m)
                last = m[0]
        return out[:count] if count else out
    if density == "accelerate":
        # from the payoff end backwards, each earlier gap longer than the
        # one after it: spacing decreases monotonically into the payoff
        ms = sorted(moments, key=lambda m: m[0])
        picks = [ms[-1]]
        gap = max(min_gap, 2.5 / fps)
        i = len(ms) - 2
        while i >= 0 and (not count or len(picks) < count):
            want = picks[-1][0] - gap * 1.45
            best = None
            for j in range(i, -1, -1):
                g = picks[-1][0] - ms[j][0]
                if g > gap * 1.12 and ms[j][0] <= want + gap * 0.5:
                    best = j
                    break
            if best is None:
                break
            gap = picks[-1][0] - ms[best][0]
            picks.append(ms[best])
            i = best - 1
        return sorted(picks, key=lambda m: m[0])
    # sparse: the strongest moments, at least SPARSE_GAP_S apart
    want = count or 2
    picks = []
    for m in sorted(moments, key=lambda m: (-m[1], m[0])):
        if all(abs(m[0] - p[0]) >= SPARSE_GAP_S for p in picks):
            picks.append(m)
        if len(picks) >= want:
            break
    return sorted(picks, key=lambda m: m[0])


def _parse_region(region):
    if region in (None, "", "none"):
        return None
    if isinstance(region, str):
        if region in ("card", "face"):
            return {"shape": region}
        return None
    return dict(region) if isinstance(region, dict) else None


# ── add_accent ───────────────────────────────────────────────────────────

def add_accent(ctx, kind, at=None, on=None, start=None, end=None, count=None,
               density=None, scope=None, region=None, frames=None,
               colour=None, intensity=None, decay_f=None, bands=None,
               seed=None):
    kind = str(kind or "").strip().lower()
    if kind not in ACCENT_KINDS + ("matte_flash",):
        return _r(f"kind must be one of {', '.join(ACCENT_KINDS)} or "
                  "matte_flash.")
    fx_type = "subject" if kind == "matte_flash" else "accent"
    import schemas
    if fx_type not in schemas.FX_TYPES:
        return _r("matte_flash writes a subject fill, and subject effects "
                  "are not available in this build. Use kind='white_hit' "
                  "for a full-frame hit.")
    refused = _supported(fx_type)
    if refused:
        return refused
    edl = _edl(ctx)
    tl = _timeline(edl)
    prog = float(tl.out_duration)
    fps = _fps(ctx, edl)
    a = 0.0 if start is None else float(start)
    b = prog if end is None else float(end)
    if not 0 <= a < b <= prog + 0.01:
        return _r(f"start/end must lie inside the program (0-{prog:.2f}s).")
    density = (density or "sparse").strip().lower()
    if density not in DENSITIES:
        return _r(f"density must be one of {', '.join(DENSITIES)}.")
    moments = None
    if at is not None:
        ats = at if isinstance(at, (list, tuple)) else [at]
        try:
            moments = [(float(t), 1.0, {"on": "time", "ref": round(float(t),
                                                                   3)})
                       for t in ats]
        except (TypeError, ValueError):
            return _r("at is a program second or a list of them.")
        bad = [t for t, _s, _b in moments if not 0 <= t < prog]
        if bad:
            return _r(f"at {bad[0]:g}s is outside the program (0-{prog:.2f}s).")
    else:
        on = (on or ("stress" if (getattr(ctx, "index", None) or {}).get(
            "words") else None))
        if on is None:
            return _r("give at= (program seconds) or on= (stress, word, "
                      "phrase_end, cut, beat, downbeat, onset).")
        on = str(on).strip().lower()
        if on not in MOMENTS:
            return _r(f"on must be one of {', '.join(MOMENTS)}.")
        if on in ("stress", "word", "phrase_end"):
            moments = _speech_moments(ctx, tl, on)
            if moments is None:
                return _r(f"on='{on}' needs the transcript; this program has "
                          "none. Use at= or on='cut'.")
        elif on == "cut":
            moments = _cut_moments(edl, tl)
        else:
            moments, why = _music_moments(ctx, edl, tl, on)
            if moments is None:
                return _r(why)
        if density in ("8ths", "16ths"):
            if on not in ("beat", "downbeat"):
                return _r(f"density='{density}' subdivides a beat grid: "
                          "use on='beat' with a track the user supplied.")
            moments = _subdivide(moments, 2 if density == "8ths" else 4)
        moments = sorted(m for m in moments if a - 1e-6 <= m[0] < b)
        if not moments:
            return _r(f"no {on} moment between {a:g}s and {b:g}s.")
        try:
            want = None if count is None else max(1, int(count))
        except (TypeError, ValueError):
            return _r("count must be a positive integer.")
        moments = _shape(moments, density, want, fps, b)
    peak_f, decay = ACCENT_SHAPE.get(kind, (1, 0))
    if frames is not None:
        try:
            peak_f = max(1, min(12, int(frames)))
        except (TypeError, ValueError):
            return _r("frames must be a whole number 1-12.")
    if decay_f is not None:
        decay = int(decay_f)
    if kind not in ("white_hit", "colour_hit", "matte_flash"):
        decay = 0
    reg = _parse_region(region)
    scope = (scope or "picture").strip().lower()
    if scope not in ("picture", "all"):
        return _r("scope is 'picture' (type untouched) or 'all' (the type "
                  "inverts too).")
    stage = "over_type" if scope == "all" else "pre_captions"
    # a flash kind is read against the photosensitivity limit after it is
    # placed (information, never a thinning: _flash_note)
    from fx_schemas.accents import FLASH_KINDS
    flashes = kind in FLASH_KINDS + ("matte_flash",) or \
        (kind == "box_invert" and reg is None)
    taken, items, seen_frames = set(), [], set()
    for t, _s, bind in moments:
        f0 = _frame(t, fps)
        if f0 in seen_frames:
            continue
        seen_frames.add(f0)
        f1 = min(_frame(prog, fps), f0 + peak_f)
        if f1 <= f0:
            continue
        if kind == "matte_flash":
            item = {"id": _new_id(edl, "mf", taken), "type": "subject",
                    "stage": "world", "start": _t(f0, fps),
                    "end": _t(f1, fps), "kind": "fill",
                    "colour": colour or "white", "decay_f": decay,
                    "bind": bind}
            if _card_exists("subject_fill_flash"):
                item["device"] = "subject_fill_flash"
        else:
            item = {"id": _new_id(edl, f"ac_{kind[:3]}", taken),
                    "type": "accent", "stage": stage, "start": _t(f0, fps),
                    "end": _t(f1, fps), "kind": kind,
                    "device": f"accent_{kind}", "bind": bind}
            if decay:
                item["decay_f"] = int(decay)
            if colour is not None and kind == "colour_hit":
                item["colour"] = colour
            elif kind == "colour_hit":
                hue = _outgoing_hue(ctx, tl, t, fps)
                if hue:
                    item["colour"] = hue
            if intensity is not None:
                item["intensity"] = float(intensity)
            if bands is not None and kind in ("rgb_slice", "box_invert"):
                item["bands"] = int(bands)
            if kind in ("box_invert", "rgb_slice", "hue_step"):
                item["seed"] = int(seed if seed is not None else len(items))
            if reg is not None:
                item["region"] = reg
        items.append(item)
    if not items:
        return _r(f"no {kind} lands inside the program between {a:g}s and "
                  f"{b:g}s; give at= with program seconds.")
    import tools_ext._write as w
    ops = [w.upsert_fx(it) for it in items]
    when = ", ".join(f"{it['start']:g}" for it in items[:8]) + \
        ("..." if len(items) > 8 else "")
    note = _flash_note(ctx, edl, items) if flashes else ""
    summary = (f"add_accent: {len(items)} {kind} at {when}s "
               f"({'scope all' if stage == 'over_type' else 'picture'})"
               f"{note}")
    out = w.commit(ctx, ops, summary)
    if out.startswith("REJECTED"):
        return out
    ids = ", ".join(it["id"] for it in items)
    return f"{out}\nids: {ids}{note}"


def _card_exists(card_id):
    try:
        import edit_batch
        return card_id in edit_batch._device_cards()
    except Exception:  # noqa: BLE001
        return False


def _outgoing_hue(ctx, tl, t, fps):
    """The dominant hue of the frame before ``t`` on the proxy (colour_hit
    with no colour: ref 01@3.833's red is the outgoing shot's)."""
    try:
        import wipe_masks
        src = tl.out_to_src(max(0.0, t - 1.0 / fps))
        if src is None:
            return None
        im = wipe_masks.grab_frame(ctx.proxy_path(), src, max_side=480)
        return wipe_masks.dominant_hue(im) if im is not None else None
    except Exception:  # noqa: BLE001
        return None


# ── add_strobe ───────────────────────────────────────────────────────────

def _frame_source(entry):
    """A strobe image from a verb argument: an FxSource dict, a project
    media key, 'src:<seconds>', 'program', or a colour."""
    if isinstance(entry, dict):
        if "source" in entry:
            return dict(entry["source"]), entry
        return dict(entry), {}
    s = str(entry or "").strip()
    low = s.lower()
    if low.startswith("src:"):
        return {"kind": "source", "src_t": float(low[4:])}, {}
    if low in ("program", "live"):
        return {"kind": "program"}, {}
    if low in ("white", "black", "accent") or (low.startswith("#")
                                                and len(low) == 7):
        return {"kind": "colour", "colour": low}, {}
    return {"kind": "asset", "asset_key": s}, {}


def add_strobe(ctx, start, end, frames=None, variant_set=None, hold=2,
               pattern=None, fit=None, negate=None, as_insert=False):
    refused = _supported("strobe")
    if refused:
        return refused
    if as_insert:
        return _r("as_insert is not available: a strobe is written as a "
                  "timeline-neutral cover (sound and timing untouched), "
                  "which is what as_insert=false gives.")
    edl = _edl(ctx)
    tl = _timeline(edl)
    prog = float(tl.out_duration)
    fps = _fps(ctx, edl)
    try:
        a, b = float(start), float(end)
        hold = max(1, min(8, int(hold or 2)))
    except (TypeError, ValueError):
        return _r("start/end are program seconds; hold is 1-8 frames.")
    if not 0 <= a < b <= prog + 0.01:
        return _r(f"start/end must lie inside the program (0-{prog:.2f}s).")
    srcs = []
    if variant_set:
        vs = variant_set if isinstance(variant_set, dict) else {}
        import fxgraph
        keys = fxgraph.peer("variants:make_variant_set", ctx,
                            vs.get("t"), vs.get("kinds") or [],
                            default=None)
        if not keys:
            return _r("variant sets come from make_variant_set (the "
                      "finishing department), which is not available here; "
                      "pass frames= (project images, 'src:<s>' clip frames, "
                      "'program', colours) instead.")
        srcs = [({"kind": "asset", "asset_key": k}, {}) for k in keys]
    for entry in frames or []:
        try:
            srcs.append(_frame_source(entry))
        except (TypeError, ValueError):
            return _r(f"cannot read strobe frame {entry!r}.")
    if not srcs:
        return _r("give frames= or variant_set=.")
    if len(srcs) > 64:
        return _r("at most 64 images.")
    neg = (negate or "none").strip().lower()
    if neg not in ("none", "alternate", "all"):
        return _r("negate is none, alternate or all.")
    fr_items = []
    for i, (src, extra) in enumerate(srcs):
        fr = {"source": src, "hold_f": int(extra.get("hold_f") or hold)}
        n = extra.get("negate")
        if n is None:
            n = neg == "all" or (neg == "alternate" and i % 2 == 1)
        if n:
            fr["negate"] = True
        fr_items.append(fr)
    f0, f1 = _frame(a, fps), _frame(b, fps)
    if f1 - f0 < min(f["hold_f"] for f in fr_items):
        return _r("the window is shorter than one hold.")
    taken = set()
    item = {"id": _new_id(edl, "st", taken), "type": "strobe",
            "stage": "pre_captions", "start": _t(f0, fps),
            "end": _t(f1, fps), "frames": fr_items,
            "device": "strobe_frames", "bind": {"on": "time", "ref": a}}
    if pattern:
        item["pattern"] = pattern
        if pattern == "random":
            item["seed"] = 1
    if fit:
        item["fit"] = fit
    # flash safety informs (p5968): a strobe is a train of full-frame
    # changes; past the limit the result says how fast, the strobe stays
    import tools_ext._write as w
    note = _flash_note(ctx, edl, [item])
    out = w.commit(ctx, [w.upsert_fx(item)],
                   f"add_strobe: {len(fr_items)} images, {hold}-frame holds, "
                   f"{item['start']:g}-{item['end']:g}s{note}")
    if out.startswith("REJECTED"):
        return out
    return f"{out}\nid: {item['id']}{note}"


# ── set_junction ─────────────────────────────────────────────────────────

def _parse_origin(origin, edl):
    if origin in (None, "", "centre", "center"):
        return None
    if isinstance(origin, dict):
        return dict(origin)
    s = str(origin).strip()
    if s == "face":
        return {"kind": "face"}
    if s.startswith("point:"):
        x, y = (float(v) for v in s[6:].split(","))
        return {"kind": "point", "point": [x, y]}
    if s in {m.get("id") for m in edl.get("motion") or []}:
        return {"kind": "glyph", "ref": s}
    raise ValueError(f"origin {s!r}: centre, face, point:x,y or a motion "
                     "item id")


_JUNCTION_DIALECT = {
    "crossfade": "dissolve", "cross_fade": "dissolve",
    "cross_dissolve": "dissolve", "crossdissolve": "dissolve",
    "fade": "dissolve", "mix": "dissolve",
    "dip_black": "fade_black", "dip_to_black": "fade_black",
    "fade_through_black": "fade_black", "fadeblack": "fade_black",
    "filmstrip": "film_strip",
    "dip_white": "hit_flash", "dip_to_white": "hit_flash",
    "flash": "hit_flash", "white_flash": "hit_flash",
    "push_left": "slide_left", "push_right": "slide_right",
    "push_up": "slide_up", "push_down": "slide_down",
    "wipe": "wipe_left",
    "cut": "none", "hard_cut": "none",
}


def _baked_cuts(ctx):
    """Source seconds of the changes of picture baked into the upload, on
    the keep grid. Two measures, each blind where the other sees: the map
    catches photos too alike for the index and lands on the exact frame, the
    index catches cuts in dark moving footage the map's floor misses."""
    import picture_map
    from tools_ext import photo_tools
    pm = photo_tools.picture_map_of(ctx)
    cuts = [float(c) for c in (pm or {}).get("cuts") or ()]
    video = (getattr(ctx, "index", None) or {}).get("video") or {}
    fps = float((pm or {}).get("fps") or video.get("fps") or 30.0)
    for shot in (getattr(ctx, "index", None) or {}).get("shots") or []:
        t = float(shot.get("start") or 0.0) if isinstance(shot, dict) else 0.0
        if t > 0 and not any(abs(t - c) < 0.1 for c in cuts):
            cuts.append(picture_map.cut_grid(int(round(t * fps)), fps))
    return tuple(sorted(cuts))


def _expose(ctx, edl, baked):
    """The keep split at ``baked``: same frames, order, timing and sound,
    with every change of picture addressable. (edl, batch operations)."""
    import picture_map
    from tools_ext import photo_tools
    pm = photo_tools.picture_map_of(ctx) or {}
    end = picture_map.cut_grid(int(pm["frames"]), float(pm["fps"])) \
        if pm.get("frames") and pm.get("fps") else None
    split, exposed = picture_map.expose(edl.get("keep") or [], baked,
                                        last_frame_end=end)
    if not exposed:
        return edl, []
    return ({**edl, "keep": split},
            [{"action": "set", "layer": "keep", "value": split}])


def _in_range(t, lo, hi):
    return (lo is None or t >= lo - 1e-3) and (hi is None or t <= hi + 1e-3)


def _clear_junctions(edl, at, cuts, lo, hi, only, fps):
    """set_junction('none'): the items a removal names."""
    items = [i for i in edl.get("fx") or [] if i.get("type") == "junction"]
    if only:
        items = [i for i in items if i.get("style") == only]
    names = None
    if at is not None:
        names = at if isinstance(at, (list, tuple)) else [at]
    elif isinstance(cuts, (list, tuple)):
        names = cuts
    if names is not None:
        reach = max(0.15, 1.5 / fps)
        items = [i for i in items if any(
            abs(float(i.get("at") or -9) - float(t)) <= reach for t in names)]
    return [i for i in items if _in_range(float(i.get("at") or 0.0), lo, hi)]


def set_junction(ctx, style, at=None, cuts=None, origin=None, duration=None,
                 count=None, direction=None, colour=None, start=None,
                 end=None, scope=None, only=None):
    from fx_schemas.accents import JUNCTION_STYLES
    style = str(style or "").strip().lower().replace("-", "_")
    # 'matched': each cut gets the device its energy calls for, measured
    # (_energy_choices). p6732/p6737: an open "improve the transitions" became
    # one dissolve on every cut and ghosted an anime edit's hard beat cuts.
    matched = style in MATCHED_STYLES
    if matched:
        style = "dissolve"          # validated here; chosen per cut below
    # One language for transitions: what set_transitions and an editor call a
    # style means its nearest junction here.
    meant = _JUNCTION_DIALECT.get(style)
    if meant:
        import agent_tools
        agent_tools.call_note(ctx, f"style {style} -> {meant}")
        style = meant
    if style.startswith("slide_"):
        # One slide, with a direction: the eased push goes all four ways.
        if direction is None:
            direction = style.split("_", 1)[1]
        style = "slide"
    if style not in JUNCTION_STYLES + ("none",):
        return _r(f"style must be one of {', '.join(JUNCTION_STYLES)} or "
                  "'none'.")
    refused = None if style == "none" else _supported("junction")
    if refused:
        return refused
    if cuts is None and isinstance(scope, str):
        cuts = {"every_cut": "every", "all": "every"}.get(scope.strip(),
                                                          scope)
    try:
        lo = None if start is None else float(start)
        hi = None if end is None else float(end)
    except (TypeError, ValueError):
        return _r("start and end are program seconds.")
    edl = _edl(ctx)
    fps = _fps(ctx, edl)
    if style == "none":
        import tools_ext._write as w
        gone = _clear_junctions(edl, at, cuts, lo, hi, only, fps)
        if not gone:
            # Hard cuts on the cutaways: their own fades and slides go.
            seams = [m for m in _overlay_seams(edl)
                     if _in_range(m[0], lo, hi)]
            if at is not None:
                names = at if isinstance(at, (list, tuple)) else [at]
                seams = [m for m in seams if any(
                    abs(m[0] - float(t)) <= 0.15 for t in names)]
            by_id = {o.get("id"): o for o in edl.get("overlays") or []
                     if isinstance(o, dict)}
            rows = {}
            for _t, _s, bind in seams:
                o = by_id.get(bind["ref"])
                if o is not None and o.get(bind["side"]) is not None:
                    rows.setdefault(o["id"], {"id": o["id"]})[
                        bind["side"]] = None
            if rows:
                return w.commit(ctx, [
                    {"action": "upsert", "layer": "overlays", "id": k,
                     "value": v} for k, v in rows.items()],
                    f"set_junction: hard cuts on {len(rows)} cutaway"
                    f"{'s' if len(rows) != 1 else ''} "
                    f"({', '.join(list(rows)[:10])}): their fades and "
                    "slides removed")
            return ("NO CHANGE: no junction device sits there. Do NOT tell "
                    "the user you changed anything.")
        ids = [i["id"] for i in gone]
        return w.commit(ctx, [w.remove_fx(i) for i in ids],
                        f"set_junction: removed {len(ids)} ("
                        f"{', '.join(ids[:10])}"
                        f"{', ...' if len(ids) > 10 else ''}); those cuts "
                        "are hard cuts again")
    keep_ops, baked = [], _baked_cuts(ctx)
    if not edl.get("split_keep_boundaries"):
        # An upload that is already a montage (p5520, a slideshow) arrives as
        # one kept span, so its cuts were invisible here and a cross-dissolve
        # was refused three requests running. Exposing them changes no frame,
        # order, timing or sound (set_transitions does the same); the
        # renderer holds the edge frames across a cut baked into the source.
        edl, keep_ops = _expose(ctx, edl, baked)
    tl = _timeline(edl)
    all_cuts = _cut_moments(edl, tl, baked)
    # The cutaways' entries and exits are changes of picture too.
    seams = _overlay_seams(edl, getattr(tl, "out_duration", None))
    if not all_cuts and not seams:
        return _r("this program has no cut to decorate.")
    if start is not None or end is not None:
        lo = float(start) if start is not None else 0.0
        hi = float(end) if end is not None else float("inf")
        all_cuts = [c for c in all_cuts if lo <= c[0] <= hi]
        seams = [c for c in seams if lo <= c[0] <= hi]
        if not all_cuts and not seams:
            return _r(f"no cut between {lo:g}s and {hi:g}s.")
    every = sorted(all_cuts + seams, key=lambda c: c[0])
    targets = []
    if at is not None:
        ats = at if isinstance(at, (list, tuple)) else [at]
        for t in ats:
            near = min(every, key=lambda c: abs(c[0] - float(t)))
            if abs(near[0] - float(t)) > 0.15:
                listed = ", ".join(f"{c[0]:.2f}" for c in every[:12])
                return _r(f"no cut at {float(t):g}s; the program cuts at "
                          f"{listed}s.")
            targets.append(near)
    else:
        mode = (cuts or "scene")
        if isinstance(mode, (list, tuple)) and len(mode) == 1 \
                and isinstance(mode[0], str):
            try:
                float(mode[0])
            except ValueError:
                mode = mode[0]      # cuts=['scene'] is cuts='scene'
        if isinstance(mode, str):
            mode = mode.strip().strip('"\'').strip().lower()
            if mode in ("all", "every_cut", "each"):
                mode = "every"
            elif mode in ("scenes", "scene_changes"):
                mode = "scene"
        if isinstance(mode, (list, tuple)):
            for t in mode:
                near = min(every, key=lambda c: abs(c[0] - float(t)))
                if abs(near[0] - float(t)) <= 0.15:
                    targets.append(near)
        elif mode == "every":
            targets = list(every)
        elif mode == "scene":
            # a cutaway coming in or going out is always a change of scene
            targets = (_scene_cuts(ctx, edl, all_cuts, baked)
                       if all_cuts else []) + list(seams)
            if not targets:
                return _r("no scene change in this program (every cut is a "
                          "jump cut inside one shot, which stays bare). Name "
                          "a cut with at=, or cuts='every' for a montage.")
        else:
            return _r("cuts is 'scene', 'every' or a list of program "
                      "seconds.")
    targets = sorted({round(t[0], 3): t for t in targets
                      if _in_range(t[0], lo, hi)}.values(),
                     key=lambda c: c[0])
    if not targets:
        return _r("no cut in that range; "
                  + (f"the program cuts at "
                     f"{', '.join(f'{c[0]:.2f}' for c in every[:12])}s."))
    seam_targets = [t for t in targets if t[2].get("on") == "overlay"]
    targets = [t for t in targets if t[2].get("on") != "overlay"]
    import tools_ext._write as w
    ops, taken, removed = [], set(), []
    existing = [i for i in edl.get("fx") or []
                if i.get("type") == "junction"]
    for t, _s, _bind in targets:
        for it in existing:
            if abs(float(it.get("at") or -9) - t) <= 1.5 / fps:
                ops.append(w.remove_fx(it["id"]))
                removed.append(it["id"])
    try:
        org = _parse_origin(origin, edl)
    except ValueError as e:
        return _r(str(e))
    d = float(duration) if duration is not None else \
        JUNCTION_DURATION.get(style, 0.4)
    d = min(max(d, 0.04), 2.0)
    items = []
    choices = _energy_choices(ctx, edl, tl, targets, every) if matched \
        else {}
    hard = 0
    for t, _s, bind in targets:
        st, dd = style, d
        if matched:
            pick = choices.get(round(t, 3))
            if pick is None:
                hard += 1           # a rhythm cut keeps its hardness
                continue
            st, dd = pick
        item = {"id": _new_id(edl, "jn", taken), "type": "junction",
                "stage": "junction", "at": round(t, 2), "style": st,
                "duration_s": round(dd, 3), "device": JUNCTION_CARDS[st],
                "bind": bind}
        if _past_a_baked_cut(tl, t, dd, baked):
            # the footage past this cut is the next picture, not a handle
            item["hold"] = True
        if org is not None:
            item["origin"] = org
        if count is not None:
            item["count"] = int(count)
        if direction is not None:
            item["direction"] = direction
        if colour is not None:
            item["colour"] = colour
        if style == "datamosh":
            item["seed"] = 1
        items.append(item)
    # What already sits on a cut stays. Rewriting it made a new version of an
    # identical edit, which cancels the preview rendering it: on p5520's replay
    # the same dissolves were reapplied while waiting and none ever finished.
    shape = ("style", "duration_s", "origin", "count", "direction", "colour")

    def _same(it):
        return next((e["id"] for e in existing
                     if abs(float(e.get("at") or -9) - it["at"]) <= 1.5 / fps
                     and all(e.get(k) == it.get(k) for k in shape)), None)
    kept = {_same(it) for it in items} - {None}
    items = [it for it in items if _same(it) is None]
    removed = [i for i in removed if i not in kept]
    ops = [w.remove_fx(i) for i in removed]
    seam_ops, seam_ids, seam_note = _overlay_seam_ops(
        edl, seam_targets, style, direction, d) if seam_targets \
        else ([], [], "")
    if not items and not ops and not keep_ops and not seam_ops:
        return (f"NO CHANGE: {style} is already on those cuts. If a preview "
                "is rendering, wait for it. Do NOT tell the user you changed "
                "anything.")
    # the cuts that flash (hit_flash, box_steps, and matte_cut, whose
    # substitute is a flash on the cut) are kept as written; past the
    # photosensitivity limit the result says how fast the film flashes
    note = ""
    if style in ("hit_flash", "box_steps", "matte_cut") or (
            matched and any(it["style"] in ("hit_flash", "box_steps",
                                            "matte_cut") for it in items)):
        note = _flash_note(ctx, edl, items, replaced=removed)
    if matched:
        from collections import Counter
        mix = Counter(it["style"] for it in items)
        style = "matched per cut (" + ", ".join(
            f"{n} {k}" for k, n in mix.most_common()) + (
            f"{', ' if mix else ''}{hard} kept hard on the rhythm"
            if hard else "") + ")"
    ops = keep_ops + ops + [w.upsert_fx(it) for it in items] + seam_ops
    where = ", ".join(f"{it['at']:g}" for it in items[:10])
    if len(items) > 10:
        where += f", ... {items[-1]['at']:g}"
    seam_line = ""
    if seam_targets:
        at_s = ", ".join(f"{t[0]:g}" for t in seam_targets[:10])
        if len(seam_targets) > 10:
            at_s += f", ... {seam_targets[-1][0]:g}"
        seam_line = (f"; {len(seam_targets)} cutaway seam"
                     f"{'s' if len(seam_targets) != 1 else ''} at {at_s}s "
                     f"laid as the overlays' own {style} ("
                     f"{', '.join(seam_ids[:10]) or 'already so'}"
                     f"{', ...' if len(seam_ids) > 10 else ''}, {d:g}s)"
                     + (f"; {seam_note}" if seam_note else ""))
    out = w.commit(ctx, ops, f"set_junction: {style} ({len(items)} of "
                   f"{len(all_cuts)} cuts, {d:g}s each)"
                   + (f" at {where}s" if items else "") + seam_line
                   + (f" (replaced {', '.join(removed[:6])}"
                      f"{', ...' if len(removed) > 6 else ''})"
                      if removed else "")
                   + (f"; exposed {len(keep_ops and baked)} cuts baked into "
                      "the upload, no frame, timing or sound changed"
                      if keep_ops else "") + note)
    if out.startswith("REJECTED"):
        return out
    shown = [it["id"] for it in items[:12]]
    more = f" and {len(items) - len(shown)} more" if len(items) > 12 else ""
    measured = _junction_measure(edl, tl, items, style, d)
    if not shown:
        shown = seam_ids[:12]
        more = (f" and {len(seam_ids) - 12} more"
                if len(seam_ids) > 12 else "")
    return (f"{out}\nids: {', '.join(shown)}{more}{note}\nTotal length and "
            "sound are unchanged. A render shows these; the Studio's live "
            "draft cannot draw them."
            + (f"\n{measured}" if measured else ""))


MATCHED_STYLES = ("matched", "auto", "per_cut", "energy", "energy_matched")
# the punctual devices a loud on-beat cut takes, in turn
_BEAT_DEVICES = ("whip_up", "pixel_stretch", "zoom_blur", "whip_down")


def _energy_choices(ctx, edl, tl, targets, every):
    """{round(cut, 3): (style, seconds) or None}: each cut's device from what
    it measures. A cut in a fast run (a shot under 1.2 s either side) or on
    the film's beat is a rhythm cut: it stays hard unless the sound hits
    there (on the beat AND in the loudest 30%), where a short whip, glitch or
    zoom blur lands on it, never two within 0.9 s. A cut between shots of
    1.2-3 s takes a quick whip or zoom blur; a cut between long shots, off
    the beat, a dissolve. Every window stays inside 40% of its shorter
    shot. Signal only: the main video's beat grid and energy
    (perception), the program's cut times."""
    import bisect
    try:
        import agent_tools
        p = agent_tools._get_perception(ctx) or {}
    except Exception:  # noqa: BLE001 — no sound read: shot lengths decide
        p = {}
    beats = sorted(float(b) for b in (p.get("beats") or [])
                   if isinstance(b, (int, float)))
    energy = [float(e) for e in (p.get("energy") or [])
              if isinstance(e, (int, float))]
    try:
        bin_s = float(p.get("energy_bin_s") or 0.5)
    except (TypeError, ValueError):
        bin_s = 0.5
    ranked = sorted(energy)
    loud_line = ranked[int(len(ranked) * 0.7)] if ranked else None
    mid_line = ranked[len(ranked) // 2] if ranked else None
    cuts = sorted(float(c[0]) for c in every)
    end = float(getattr(tl, "out_duration", 0) or (cuts[-1] + 3 if cuts
                                                   else 0))
    out, last_device, turn = {}, -9.0, 0
    for t, _s, _bind in sorted(targets, key=lambda c: c[0]):
        t = float(t)
        k = bisect.bisect_left(cuts, t - 1e-3)
        before = t - (cuts[k - 1] if k > 0 else 0.0)
        nxt = next((c for c in cuts[k:] if c > t + 1e-3), end)
        after = max(0.0, nxt - t)
        shortest = max(0.05, min(before, after))
        src = None
        try:
            src = tl.out_to_src(t)
        except Exception:  # noqa: BLE001 — a cut inside an insert
            src = None
        on_beat = False
        if src is not None and beats:
            j = bisect.bisect_left(beats, src)
            on_beat = any(abs(beats[i] - src) <= 0.09
                          for i in (j - 1, j) if 0 <= i < len(beats))
        loud = False
        if src is not None and energy and loud_line is not None:
            e = energy[min(len(energy) - 1, max(0, int(src / bin_s)))]
            loud = e >= loud_line and e > mid_line
        cap = 0.4 * shortest
        if shortest < 1.2 or on_beat:
            if on_beat and loud and t - last_device >= 0.9:
                out[round(t, 3)] = (_BEAT_DEVICES[turn % len(_BEAT_DEVICES)],
                                    max(0.08, min(0.2, cap)))
                turn += 1
                last_device = t
            else:
                out[round(t, 3)] = None
        elif shortest < 3.0:
            out[round(t, 3)] = (("whip_up", "zoom_blur")[turn % 2],
                                max(0.1, min(0.28, cap)))
            turn += 1
        else:
            out[round(t, 3)] = ("dissolve", max(0.2, min(0.55, cap)))
    return out


# Styles that lay the outgoing and incoming pictures over each other for the
# whole window (renderer.BLEND_JUNCTION_STYLES).
_BLEND_STYLES = ("dissolve", "double_exposure", "fadegrays")


def _junction_measure(edl, tl, items, style, d):
    """MEASURED: what the placed junctions do to this film, in numbers the
    editor decides with (never a refusal): how much of the film shows two
    pictures at once, the shortest shot a window sits in, and how many cuts
    are baked into the upload (no handles)."""
    if not items:
        return ""
    try:
        import timeline as _tl
        blocks = _tl.program_blocks(edl)
        total = float(tl.out_duration) or 0.0
    except Exception:  # noqa: BLE001 - a measurement is optional
        return ""
    if total <= 0:
        return ""
    def shot_len(t, side):
        for b in blocks:
            if side == "out" and abs(float(b["out_end"]) - t) < 0.06:
                return float(b["out_end"]) - float(b["out_start"])
            if side == "in" and abs(float(b["out_start"]) - t) < 0.06:
                return float(b["out_end"]) - float(b["out_start"])
        return None
    lens = [x for it in items for x in (shot_len(float(it["at"]), "out"),
                                        shot_len(float(it["at"]), "in"))
            if x]
    covered = min(total, d * len(items))
    held = sum(1 for it in items if it.get("hold"))
    parts = []
    if style in _BLEND_STYLES:
        parts.append(f"{len(items)} x {d:g} s {style} put two pictures on "
                     f"screen at once for {covered:.1f} s of the "
                     f"{total:.1f} s film ({100 * covered / total:.0f}%)")
    else:
        parts.append(f"{len(items)} x {d:g} s {style} windows cover "
                     f"{covered:.1f} s of the {total:.1f} s film "
                     f"({100 * covered / total:.0f}%)")
    if lens:
        short = min(lens)
        parts.append(f"the shortest shot beside one is {short:.1f} s, and "
                     f"its window takes {min(100, 100 * d / 2 / short):.0f}% "
                     "of it")
    if held:
        parts.append(
            f"{held} of these cuts are baked into the upload (no footage "
            "past them): "
            + ("each side plays its own frames on time and holds its edge "
               "frame only while it is the fainter picture"
               if style in _BLEND_STYLES else
               "each side's frames are spread across the window"))
    if style in _BLEND_STYLES and len(items) > 2 and d > 0.5:
        parts.append("a hard cut, a 0.2-0.4 s dissolve, a dip or a flash at "
                     "the turns reads cleaner than a long dissolve on every "
                     "join (read_skill transitions, ELEVATED)")
    return "MEASURED: " + "; ".join(parts) + "."


def _past_a_baked_cut(tl, t, d, baked):
    """Does a window of ``d`` at program second ``t`` reach a baked cut on
    either side's source?"""
    reach = d / 2.0 + 0.1
    for src in (tl.out_to_src(t - 1e-3), tl.out_to_src(t + 1e-3)):
        if src is not None and any(abs(c - float(src)) <= reach
                                   for c in baked):
            return True
    return False


def _scene_cuts(ctx, edl, all_cuts, baked=()):
    """The cuts where the footage changes shot (timeline.transition_
    junctions' 'scene' rule): jump cuts inside one take stay bare, and a
    change of picture the upload carries always counts."""
    def measured(cut):
        ref = cut[2].get("ref") if isinstance(cut[2], dict) else None
        return ref is not None and any(abs(float(ref) - c) < 2e-2
                                       for c in baked)
    try:
        import timeline
        probe = dict(edl)
        probe["effects"] = dict(edl.get("effects") or {})
        probe["effects"]["transition"] = {"style": "dip_black",
                                          "scope": "scene"}
        blocks = timeline.program_blocks(edl)
        juncs = timeline.transition_junctions(
            probe, getattr(ctx, "index", None) or {}, n_blocks=len(blocks))
        times = {round(float(blocks[k]["out_end"]), 3) for k in juncs
                 if 0 <= k < len(blocks) - 1}
    except Exception:  # noqa: BLE001
        return list(all_cuts)
    return [c for c in all_cuts if round(c[0], 3) in times or measured(c)]


# ── remove_punctuation ──────────────────────────────────────────────────

def remove_punctuation(ctx, ids):
    edl = _edl(ctx)
    fx = [i for i in edl.get("fx") or [] if isinstance(i, dict)]
    mine = {i["id"]: i for i in fx if i.get("type") in PUNCTUATION_TYPES
            or (i.get("type") == "subject" and str(i.get("id", ""))
                .startswith("mf"))}
    if ids in ("all", ["all"]):
        ids = list(mine)
    if isinstance(ids, str):
        ids = [ids]
    ids = [str(i) for i in ids or []]
    from tools_ext._write import removal_targets
    current = mine
    ids, note = removal_targets(ids, current, "punctuation")
    if not ids:
        return note
    import tools_ext._write as w
    return w.commit(ctx, [w.remove_fx(i) for i in ids],
                    f"remove_punctuation: {', '.join(ids)}") + (" " + note if note else "")


# ── re-solve on a keep change (hooks.on_keep_change) ────────────────────

# Built into hooks.on_keep_change at integration, so the backend's Studio
# keep path drops orphaned junctions too (it never loads tools_ext).
import hooks as _hooks  # noqa: E402

_drop_orphan_junctions = _hooks._drop_orphan_junctions


# ── catalog ──────────────────────────────────────────────────────────────

_REGION = {"type": "object", "description":
           "FxRegion: {shape: card|face|rect|ellipse|polygon|glyph, box?, "
           "points?, ref?, invert?, feather_px?}"}

TOOL_SPECS = {
    "add_accent": (
        add_accent,
        "1-N-frame punctuation on the speech: negative, white_hit (peak + "
        "decay), colour_hit (the outgoing shot's hue), threshold, posterize, "
        "mono, mirror, hue_step, rgb_slice, box_invert; kind='matte_flash' "
        "fills the subject. Place with at= (program seconds) or on=stress|"
        "word|phrase_end|cut (beat|downbeat|onset only on a track the USER "
        "supplied) inside start/end, shaped by density: sparse (strongest, "
        ">=2s apart), pulse, accelerate (gaps shrink into the payoff), 8ths/"
        "16ths (beat grids). scope='all' inverts the type too. region "
        "{shape:'card'} clips to the picture card. Flash safety keeps <=3 "
        "full-frame flashes a second unless the user asked for strobing. "
        "Adds no sound or zoom. One punctuation family per section; never "
        "inside a payoff hold.",
        {"kind": {"type": "string", "enum": list(ACCENT_KINDS)
                  + ["matte_flash"]},
         "at": {"type": ["number", "array"], "items": {"type": "number"}},
         "on": {"type": "string", "enum": list(MOMENTS)},
         "start": {"type": "number"}, "end": {"type": "number"},
         "count": {"type": "integer", "minimum": 1},
         "density": {"type": "string", "enum": list(DENSITIES)},
         "scope": {"type": "string", "enum": ["picture", "all"]},
         "region": _REGION,
         "frames": {"type": "integer", "minimum": 1, "maximum": 12},
         "colour": {"type": "string"},
         "intensity": {"type": "number", "minimum": 0, "maximum": 1},
         "decay_f": {"type": "integer", "minimum": 0, "maximum": 12},
         "bands": {"type": "integer", "minimum": 2, "maximum": 32},
         "seed": {"type": "integer", "minimum": 0}}),
    "add_strobe": (
        add_strobe,
        "A frame-exact strobe over start-end: images held hold (1-8) frames "
        "each, cycled by pattern (sequence|pingpong|random). frames: project "
        "media keys, 'src:<seconds>' (a clip frame), 'program' (the live "
        "picture), colours, or {source, hold_f, negate}; variant_set {t, "
        "kinds} uses make_variant_set. negate: none|alternate|all. fit: "
        "cover|contain|register (register = every image on the first one's "
        "pixels). A timeline-neutral cover: sound and timing untouched. More "
        "than 3 changes a second needs the user's ask (flash safety).",
        {"start": {"type": "number"}, "end": {"type": "number"},
         "frames": {"type": "array", "items": {}},
         "variant_set": {"type": "object"},
         "hold": {"type": "integer", "minimum": 1, "maximum": 8},
         "pattern": {"type": "string",
                     "enum": ["sequence", "pingpong", "random"]},
         "fit": {"type": "string", "enum": ["cover", "contain", "register"]},
         "negate": {"type": "string", "enum": ["none", "alternate", "all"]},
         "as_insert": {"type": "boolean"}}),
    "set_junction": (
        set_junction,
        "Transitions at real cuts in ONE call, every change of picture "
        "baked into an upload included: never per cut. Length and sound "
        "never move. matched (each cut its own device from its measured "
        "energy: beat and fast-run cuts stay hard, the loud beats a short "
        "whip/glitch/zoom blur, mid-length shots a quick whip, slow long "
        "shots a dissolve; the fit for 'improve the transitions'), dissolve (both pictures "
        "at once; 0.2-0.5 s on moving footage), slide (direction left|right|up|down), film_strip "
        "(both pictures travel as one), fade_black (through black), fadegrays, "
        "pixelize, radial, slices, "
        "wipe_left/right/up/down, iris, columns, staircase, box_steps, bands, "
        "letter_window (origin = a motion item id), matte_cut, "
        "double_exposure, pixel_stretch, hit_flash, whip_up/down, zoom_blur, "
        "radial_blur, datamosh; 'none' removes. Whole film by default; "
        "start/end (program seconds) for a range; at= one cut; cuts='scene' "
        "(default: real picture changes; jump cuts bare)|'every'|"
        "[seconds]. Again on those cuts replaces them; "
        "style='none' with a range or only=<style> takes some off. origin: "
        "centre|face|point:x,y|<motion id>. Craft: read_skill transitions.",
        {"style": {"type": "string"},
         "at": {"type": ["number", "array"], "items": {"type": "number"}},
         "cuts": {"type": ["string", "array"], "items": {"type": "number"}},
         "start": {"type": "number"}, "end": {"type": "number"},
         "only": {"type": "string"},
         "origin": {"type": ["string", "object"]},
         "duration": {"type": "number", "minimum": 0.04, "maximum": 2},
         "count": {"type": "integer", "minimum": 2, "maximum": 32},
         "direction": {"type": "string",
                       "enum": ["left", "right", "up", "down", "in", "out"]},
         "colour": {"type": "string"}}),
    "remove_punctuation": (
        remove_punctuation,
        "Remove accents, strobes, junction devices and matte flashes by id "
        "(get_edl fx), or ids='all'.",
        {"ids": {"type": ["array", "string"], "items": {"type": "string"}}}),
}

REQUIRED_ARGS = {"add_accent": ["kind"], "add_strobe": ["start", "end"],
                 "set_junction": ["style"], "remove_punctuation": ["ids"]}

WRITE_TOOLS = {"add_accent", "add_strobe", "set_junction",
               "remove_punctuation"}

COMPACT = {
    "add_accent": (
        "1-N-frame accents (negative, white_hit, colour_hit, threshold, "
        "posterize, mono, mirror, hue_step, rgb_slice, box_invert; "
        "matte_flash = subject fill). at= seconds, or on=stress|word|"
        "phrase_end|cut (beat/downbeat/onset only on the user's track) in "
        "start/end with density sparse|pulse|accelerate|8ths|16ths. "
        "scope='all' inverts type; region {shape:'card'}. <=3 flashes/s "
        "unless the user asked. No sound, no zoom."),
    "add_strobe": (
        "Frame-exact strobe over start-end: frames (media keys, 'src:<s>', "
        "'program', colours) or variant_set, hold 1-8 frames, pattern, "
        "negate none|alternate|all, fit cover|contain|register. Timeline-"
        "neutral. >3 changes/s needs the user's ask."),
    "set_junction": (
        "Transitions in ONE call, on every cut or in start/end, baked "
        "slideshow cuts included; length and sound never move: dissolve "
        "0.3-2 s, slide (direction), film_strip, fade_black, fadegrays, "
        "pixelize, radial, "
        "slices, wipe_*, iris, columns, staircase, box_steps, bands, "
        "letter_window, matte_cut, double_exposure, pixel_stretch, hit_flash, "
        "whip_up/down, zoom_blur, radial_blur, datamosh; 'none' removes (with "
        "start/end or only=<style>). at= one cut, or cuts='scene'|'every'."),
    "remove_punctuation": "Remove accents/strobes/junctions by ids (or 'all').",
}

