"""Department ``compositing``: track 1E's verbs (INTERFACES_W1.md §4).

Grade windows, colour isolation, LUT import, shot match, picture finishes
and the Variant Forge. Every write verb SOLVES its arguments (an 'auto'
hue, a shot-match cube, the Look's brand hue) into apply_edit_batch
operations and commits them through ``tools_ext._write.commit``, so a verb
and a stale MCP client's ``apply_edit_batch`` validate the very same items
(``fx_schemas/finish.py``). Skill: ``skills/finishing.md`` (it lists the
exact batch operations for every device here).

Owner rules: nothing here adds music, a sound or a zoom; a short
luminance-flipping finish counts as a flash (``FinishFx.flash_times``) and
the export's flash gate judges it.
"""

import hashlib
import json
import os

DEPARTMENT = "compositing"

# Pinned verb names (INTERFACES_W1.md §4). Renaming one is a round-lead
# change: 1F's planner, the skills and the refbench agent cases name them.
VERBS = ("set_grade_window", "isolate_colour", "import_lut", "match_grade",
         "add_finish", "make_variant_set", "remove_finish")

FINISH_KINDS = ("lcd", "crt", "led", "halftone", "xerox", "band_tear",
                "film", "thermal", "xray", "blueprint", "line_art",
                "solarise", "posterise", "kaleidoscope", "pixel_stretch",
                "night_vision")
GRADE_FIELDS = ("saturation", "ev", "contrast", "temperature", "tint",
                "split_tone", "protect", "ramp_in_f", "ramp_out_f", "region")
LUT_MAX_BYTES = 16 * 1024 * 1024
# shot match: frames sampled from the section and around the hero frame
MATCH_FRAMES, HERO_FRAMES = 5, 3
MATCH_LIMIT_LAB = 40.0


# ── shared helpers ──────────────────────────────────────────────────────

def _edl(ctx):
    row = ctx.latest_edl()
    return row["json"], row["version"]


def _program_s(edl):
    import schemas
    try:
        return float(schemas.program_duration(edl) or 0.0)
    except Exception:  # noqa: BLE001
        return 0.0


def _num(v, name):
    try:
        return float(v)
    except (TypeError, ValueError):
        raise ValueError(f"{name} must be a number of seconds")


def _window(edl, start, end):
    """[start, end) program seconds, defaulting to the whole program."""
    prog = _program_s(edl)
    s = 0.0 if start is None else _num(start, "start")
    e = prog if end is None else _num(end, "end")
    s, e = round(max(0.0, s), 2), round(min(prog, e), 2)
    if e - s < 0.01:
        raise ValueError(f"the window {s:g}-{e:g}s is empty (the program "
                         f"is {prog:.2f}s)")
    return s, e


def _fps(ctx):
    try:
        return float(((ctx.index or {}).get("video") or {}).get("fps")
                     or 30.0)
    except (TypeError, ValueError, AttributeError):
        return 30.0


def _render_rates(fps):
    """The frame rates this edit renders at: the final's (the source rate,
    at most 60) first, then the preview's (capped by PREVIEW_MAX_FPS)."""
    final = max(1.0, min(float(fps or 30.0), 60.0))
    try:
        import config
        cap = float(getattr(config, "PREVIEW_MAX_FPS", 30.0) or 0.0)
    except Exception:  # noqa: BLE001
        cap = 30.0
    preview = min(final, cap) if cap else final
    return (final,) if abs(preview - final) < 1e-6 else (final, preview)


def _cut_time(cut, rates):
    """The centisecond an fx edge is stored at so it lands ON the cut's
    first frame (renderer.first_frame_at, ceil) where an fx window's frame
    is round(t * fps): on the final's rate, and on the preview's too
    whenever one centisecond serves both. (Rounding the frame time UP to
    the centisecond, as before, overshot by up to 0.6 frame at 59.94 fps:
    a fifth of cuts started a frame late, and 30 fps previews of 50 / 59.94
    sources missed by a frame on a third.)"""
    import math
    import fxprims
    import renderer
    want = [(f, renderer.first_frame_at(cut, f)) for f in rates]
    k0 = want[0][1] / fxprims.fps3(want[0][0])
    best = None
    for c in range(int(math.floor(cut * 100)) - 4,
                   int(math.ceil(cut * 100)) + 8):
        t = c / 100.0
        hits = [fxprims.frame_at(t, f) == k for f, k in want]
        score = (hits[0], sum(hits), -abs(t - k0))
        if best is None or score > best[0]:
            best = (score, t)
    return best[1]


def _snap_to_cuts(edl, s, e, fps):
    """Edges within 1.5 frames of a cut land ON the cut's first frame.

    The render starts each block on first_frame_at(T) (ceil), while an fx
    window's frames are round(t * fps): a section written at the cut's
    exact program second (7.99 at 29.97 -> frame 239.46) would start a
    frame BEFORE the shot changes. Snapped (``_cut_time``), it starts on
    it, on the final and the preview alike."""
    try:
        from timeline import Timeline
        tl = Timeline(edl.get("keep") or [], edl.get("inserts") or [],
                      edl.get("speed") or [])
        cuts = [float(o) for o in tl.offsets[1:]]
    except Exception:  # noqa: BLE001 — snapping is a refinement
        return s, e
    rates = _render_rates(fps)

    def snap(t):
        for c in cuts:
            if abs(t - c) * rates[0] <= 1.5:
                try:
                    return _cut_time(c, rates)
                except Exception:  # noqa: BLE001
                    return t
        return t
    return round(snap(s), 2), round(snap(e), 2)


def _obj(v, name):
    if v is None or isinstance(v, (dict, list)):
        return v
    if isinstance(v, str):
        try:
            return json.loads(v)
        except ValueError:
            raise ValueError(f"{name} must be an object")
    raise ValueError(f"{name} must be an object")


def _new_id(edl, prefix):
    used = {str(i.get("id")) for i in edl.get("fx") or []
            if isinstance(i, dict)}
    n = 1
    while f"{prefix}{n}" in used:
        n += 1
    return f"{prefix}{n}"


def _accent(edl):
    """The Look's accent (the captions' highlight colour), the brand hue,
    or None."""
    cap = edl.get("captions")
    style = (cap.get("style") or {}) if isinstance(cap, dict) else {}
    c = str(style.get("highlight_color") or "").strip().lower()
    if len(c) == 7 and c.startswith("#"):
        return c
    return None


def _unavailable(fx_type):
    """'UNAVAILABLE ...' when the render service answers and cannot draw
    this fx type; '' otherwise (unknown is not "no")."""
    try:
        import remote
        if remote.executor_supports(f"fx:{fx_type}") is False:
            return (f"UNAVAILABLE: the render service does not draw "
                    f"{fx_type} yet (a deploy is rolling out); nothing was "
                    "written.")
    except Exception:  # noqa: BLE001
        pass
    return ""


def _commit(ctx, ops, summary):
    from tools_ext import _write
    return _write.commit(ctx, ops, summary)


def _upsert(item):
    from tools_ext import _write
    return _write.upsert_fx({k: v for k, v in item.items()
                             if v is not None})


def _rejected(msg):
    return f"REJECTED: {msg}"


# ── set_grade_window ────────────────────────────────────────────────────

def set_grade_window(ctx, start=None, end=None, saturation=None, ev=None,
                     contrast=None, temperature=None, tint=None,
                     split_tone=None, protect=None, ramp_in_f=None,
                     ramp_out_f=None, region=None, stage=None, id=None):
    edl, _v = _edl(ctx)
    try:
        s, e = _window(edl, start, end)
        s, e = _snap_to_cuts(edl, s, e, _fps(ctx))
        split_tone = _obj(split_tone, "split_tone")
        region = _obj(region, "region")
    except ValueError as x:
        return _rejected(str(x))
    if isinstance(protect, str):
        protect = [p.strip() for p in protect.split(",") if p.strip()]
    contrast, c_note = _contrast_factor(contrast)
    vals, clamp_note = _clamp_grade(
        {"saturation": saturation, "ev": ev, "temperature": temperature,
         "tint": tint, "ramp_in_f": ramp_in_f, "ramp_out_f": ramp_out_f})
    saturation, ev, temperature, tint = (vals["saturation"], vals["ev"],
                                         vals["temperature"], vals["tint"])
    ramp_in_f, ramp_out_f = vals["ramp_in_f"], vals["ramp_out_f"]
    split_tone, st_note = _split_tone_value(split_tone)
    c_note = c_note + clamp_note + st_note
    acc = _accent(edl)
    if isinstance(split_tone, dict) and acc:
        # 'accent' is the Look's accent: solved now, stored as its hex
        split_tone = {k: (acc if v == "accent" else v)
                      for k, v in split_tone.items()}
    item = {"id": id or _new_id(edl, "gw"), "type": "grade_window",
            "stage": stage or "world", "start": s, "end": e,
            "saturation": saturation, "ev": ev, "contrast": contrast,
            "temperature": temperature, "tint": tint,
            "split_tone": split_tone, "protect": protect or None,
            "ramp_in_f": ramp_in_f or 0, "ramp_out_f": ramp_out_f or 0,
            "region": region,
            "device": "grade_split_tone" if split_tone else "grade_section"}
    if protect and "brand" in protect:
        item["brand_hue"] = _accent(edl)
    gone = _unavailable("grade_window")
    if gone:
        return gone
    out = _commit(ctx, [_upsert(item)], f"grade window {item['id']} "
                  f"{s:g}-{e:g}s") + c_note
    if ev or (contrast not in (None, 1.0)):
        lv = _levelled_under(edl, s, e, item["id"])
        if lv:
            # #2745 (q1208 req3): manual lifts gwb1-4 landed on spans the
            # leveller had already brought to the hero's light, and doubled
            # it. Say what is under this window so the move is meant.
            out += ("\nUnder this window the angle levelling already puts "
                    "the picture at the hero's light (" + ", ".join(lv) +
                    "); this ev/contrast applies on top of that level. "
                    "To re-level instead, run match_grade(to='angles') "
                    "again (it re-measures every angle).")
    return out


def _levelled_under(edl, s, e, own_id):
    """Ids of the angle-levelling windows that overlap [s, e)."""
    out = []
    for it in edl.get("fx") or []:
        if not isinstance(it, dict) or it.get("type") != "grade_window":
            continue
        iid = str(it.get("id", ""))
        if iid == own_id or not iid.startswith("gwa"):
            continue
        if float(it.get("start", 0)) < e and float(it.get("end", 0)) > s:
            out.append(iid)
    return out[:8]


# #2177 (p6576): temperature -1.2/-2/-4 and a split_tone shape were refused
# four times ("EDL shape invalid"). A value past its range is the strongest
# move the grade can make in that direction: clamp it and say so.
GRADE_RANGES = {"saturation": (0.0, 2.0), "ev": (-4.0, 4.0),
                "temperature": (-1.0, 1.0), "tint": (-1.0, 1.0),
                "ramp_in_f": (0, 48), "ramp_out_f": (0, 48)}


def _clamp_grade(values):
    out, notes = {}, []
    for k, v in values.items():
        if v is None or v == "":
            out[k] = None
            continue
        try:
            f = float(v)
        except (TypeError, ValueError):
            out[k] = None
            notes.append(f"{k}={v!r} is not a number, left unchanged")
            continue
        lo, hi = GRADE_RANGES[k]
        c = min(hi, max(lo, f))
        if k.startswith("ramp"):
            c = int(round(c))
        if abs(c - f) > 1e-9:
            notes.append(f"{k} {f:g} -> {c:g} (its range is {lo:g}..{hi:g})")
        out[k] = c
    if not notes:
        return out, ""
    return out, (" NOTE: clamped " + "; ".join(notes) + ". For a cast "
                 "stronger than the range, match_grade(to='neutral') measures and "
                 "removes it per shot.")


def _colour_hex(v):
    """A colour in any common shape ('#rgb', 'rrggbb', [r,g,b] 0-255 or 0-1,
    {r,g,b}) as '#rrggbb', a known colour name as itself, else None."""
    import fx_schemas
    if isinstance(v, str):
        t = v.strip().lower()
        if t in fx_schemas.COLOUR_NAMES:
            return t
        h = t.lstrip("#")
        if len(h) == 3:
            h = "".join(c * 2 for c in h)
        if len(h) == 6:
            try:
                int(h, 16)
                return "#" + h
            except ValueError:
                return None
        return None
    if isinstance(v, dict) and v.get("hue") is not None:
        # {hue, strength|amount|saturation} (p6562, p6576): the hue at that
        # strength as a colour
        import colorsys
        try:
            h = (float(v["hue"]) % 360.0) / 360.0
            amt = next((float(v[k]) for k in ("strength", "amount", "saturation",
                                               "sat") if v.get(k) is not None), 0.5)
        except (TypeError, ValueError):
            return None
        r, g, b = colorsys.hsv_to_rgb(h, min(1.0, max(0.05, amt)), 1.0)
        return "#" + "".join(f"{int(round(c * 255)):02x}" for c in (r, g, b))
    if isinstance(v, dict):
        v = [v.get("r"), v.get("g"), v.get("b")]
    if isinstance(v, (list, tuple)) and len(v) == 3:
        try:
            rgb = [float(x) for x in v]
        except (TypeError, ValueError):
            return None
        if max(rgb) <= 1.0:
            rgb = [x * 255 for x in rgb]
        return "#" + "".join(f"{int(min(255, max(0, round(x)))):02x}"
                             for x in rgb)
    return None


def _split_tone_value(st):
    """(split_tone, note): colours coerced to '#rrggbb', balance clamped; a
    missing side takes neutral grey so the other side still lands."""
    if not isinstance(st, dict):
        return st, ""
    out, notes = dict(st), []
    for side in ("shadows", "highlights"):
        raw = st.get(side)
        if raw == "accent":
            continue
        h = _colour_hex(raw) if raw is not None else None
        if h is None:
            out[side] = "#808080"
            notes.append(f"split_tone.{side} {raw!r} read as neutral")
        elif h != raw:
            out[side] = h
            notes.append(f"split_tone.{side} {raw!r} -> {h}")
    if st.get("balance") is not None:
        try:
            b = float(st["balance"])
            out["balance"] = min(1.0, max(-1.0, b))
        except (TypeError, ValueError):
            out.pop("balance", None)
    return out, (" NOTE: " + "; ".join(notes) + "." if notes else "")


# Contrast is a FACTOR (1.0 leaves it; the schema floor is 0.25). Earnings
# run (w1023): contrast 0.1 (4566 job 96714, 4570 job 98438) and -0.08
# (4578 job 96468) were refused by the schema — a change written as a delta
# (+10%, -8%). A value under the floor can only mean that: read as 1 + it.
CONTRAST_FLOOR = 0.25


def _contrast_factor(v):
    try:
        f = float(v) if v is not None and v != "" else None
    except (TypeError, ValueError):
        return v, ""
    if f is None or f >= CONTRAST_FLOOR or not -0.75 < f:
        return v, ""
    g = round(1.0 + f, 3)
    return g, (f"\nNOTE: contrast is a factor (1.0 = unchanged): {f:g} was "
               f"read as a change of {f:+g}, contrast {g:g}.")


# ── isolate_colour ──────────────────────────────────────────────────────

def isolate_colour(ctx, hue="auto", keep="hue", start=None, end=None,
                   tolerance=None, softness=None, keep_skin=False):
    edl, _v = _edl(ctx)
    try:
        s, e = _window(edl, start, end)
        s, e = _snap_to_cuts(edl, s, e, _fps(ctx))
    except ValueError as x:
        return _rejected(str(x))
    keep = (keep or "hue").strip().lower()
    if keep not in ("hue", "subject", "both"):
        return _rejected("keep is hue, subject or both")
    h = str(hue or "auto").strip().lower()
    solved = ""
    if keep in ("hue", "both") and (h == "auto" or tolerance is None):
        # the hue (when auto) and the key's width, solved from this window
        import gradewin
        got, tol, soft = gradewin.auto_key(ctx, s, e,
                                           None if h == "auto" else h)
        if h == "auto":
            if not got:
                return _rejected("no clear colour to keep in that window; "
                                 "name the hue as #rrggbb")
            h = got
            solved = f" (auto: {h}"
        if tolerance is None and tol is not None:
            tolerance, softness = tol, (softness if softness is not None
                                        else soft)
            solved += (", " if solved else " (") + \
                f"key +-{tolerance * 180:.0f} deg"
        solved += ")" if solved else ""
    import schemas
    if keep in ("subject", "both"):
        # keeping the SUBJECT is track 1B's subject isolate
        # (INTERFACES_W1 §3.7); written only where that type exists
        if "subject" not in schemas.FX_TYPES:
            return ("UNAVAILABLE: keeping the subject in colour needs the "
                    "subject effects, which this server does not have yet; "
                    "isolate_colour(keep='hue') keeps a colour now.")
        item = {"id": _new_id(edl, "sx"), "type": "subject",
                "stage": "world", "start": s, "end": e, "kind": "isolate",
                "hue": None if keep == "subject" else h,
                "hue_op": None if keep == "subject" else "union"}
        return _commit(ctx, [_upsert(item)], f"subject kept in colour "
                       f"{s:g}-{e:g}s{solved}")
    iso = {"hue": h}
    if tolerance is not None:
        iso["tolerance"] = tolerance
    if softness is not None:
        iso["softness"] = softness
    item = {"id": _new_id(edl, "gw"), "type": "grade_window",
            "stage": "world", "start": s, "end": e, "isolate": iso,
            "protect": ["skin"] if keep_skin else None,
            "device": "grade_isolate_hue"}
    gone = _unavailable("grade_window")
    if gone:
        return gone
    return _commit(ctx, [_upsert(item)], f"kept {h} in colour, the rest "
                   f"mono, {s:g}-{e:g}s{solved}")


# ── LUT assets ──────────────────────────────────────────────────────────

def _store_lut(ctx, text, origin, meta=None):
    """Upload canonical .cube text as a project asset; returns its key.
    LUTs are 'sheet' assets (internal artefacts, never in the media tray;
    assets.kind has no 'lut' and Wave 1 applies no migration)."""
    import db as dbx
    import storage
    sha = hashlib.sha256(text.encode()).hexdigest()
    key = f"generated/{ctx.project_id}/lut-{sha[:16]}.cube"
    path = os.path.join(ctx.workdir, f"lut-{sha[:16]}.cube")
    with open(path, "w") as f:
        f.write(text)
    storage.upload_file(path, key, "text/plain")
    try:
        import edit_batch
        if key in (ctx.db.run(edit_batch.project_media_keys,
                              ctx.project_id) or ()):
            return key            # the same cube again: one asset row
    except Exception:  # noqa: BLE001
        pass
    ctx.db.run(dbx.insert_asset, ctx.project_id, "sheet", key,
               bytes_=os.path.getsize(path), sha256=sha,
               meta=dict({"filename": os.path.basename(key), "lut": True,
                          "origin": origin, "generated": True},
                         **(meta or {})))
    return key


def _read_lut_source(ctx, asset_key=None, url=None):
    """(lutlib.Lut, raw text, source label) from a project asset or a URL;
    ValueError with the reason."""
    import lutlib
    local = os.path.join(ctx.workdir, "import_" + hashlib.sha256(
        str(asset_key or url).encode()).hexdigest()[:12] + ".cube")
    if asset_key:
        import edit_batch
        import storage
        keys = ctx.db.run(edit_batch.project_media_keys, ctx.project_id)
        if asset_key not in keys:
            raise ValueError("that asset is not in this project")
        size = storage.object_bytes(asset_key)
        if size is not None and size > LUT_MAX_BYTES:
            # a video named by mistake: refused before a byte is fetched
            raise ValueError("that asset is larger than 16 MB, so it is not "
                             "a .cube LUT")
        storage.download_to(asset_key, local)
        src = asset_key
    elif url:
        import net_fetch
        try:
            net_fetch.download(url, local, max_bytes=LUT_MAX_BYTES,
                               timeout_s=30)
        except Exception as e:  # noqa: BLE001
            raise ValueError(f"could not fetch the LUT ({str(e)[:160]})")
        src = url
    else:
        raise ValueError("give asset_key (a .cube in this project) or url")
    with open(local, "rb") as f:
        raw = f.read(LUT_MAX_BYTES + 1)
    if len(raw) > LUT_MAX_BYTES:
        raise ValueError("the LUT file is larger than 16 MB")
    try:
        lut = lutlib.parse_cube(raw)
    except lutlib.LutError as e:
        raise ValueError(f"not a usable .cube: {e}")
    return lut, src


def import_lut(ctx, asset_key=None, url=None, start=None, end=None,
               strength=1.0):
    import lutlib
    edl, _v = _edl(ctx)
    try:
        s, e = _window(edl, start, end)
        s, e = _snap_to_cuts(edl, s, e, _fps(ctx))
        lut, src = _read_lut_source(ctx, asset_key, url)
    except ValueError as x:
        return _rejected(str(x))
    text = lutlib.cube_text(lut, title=lut.title or "imported")
    key = _store_lut(ctx, text, "import", {"source": str(src)[:300],
                                           "size": lut.size})
    item = {"id": _new_id(edl, "gw"), "type": "grade_window",
            "stage": "world", "start": s, "end": e,
            "lut": {"asset_key": key, "strength": float(strength
                                                       if strength is not None
                                                       else 1.0),
                    "origin": "import"},
            "device": "grade_lut_import"}
    gone = _unavailable("grade_window")
    if gone:
        return gone
    return _commit(ctx, [_upsert(item)], f"LUT {lut.size}^3 "
                   f"({lut.source_kind}) applied {s:g}-{e:g}s")


# ── match_grade ─────────────────────────────────────────────────────────

def _frames(ctx, edl, times):
    """RGB arrays of the PROGRAM picture at ``times``: the main footage where
    it plays, and (#2097) a spliced insert's own frames where it plays. Before,
    every time inside an insert was skipped (out_to_src is None there), so a
    matched insert section answered "could not read frames" every time."""
    import numpy as np
    from PIL import Image
    import media
    from timeline import Timeline
    inserts = edl.get("inserts") or []
    tl = Timeline(edl.get("keep") or [[0, ctx.duration]],
                  inserts, edl.get("speed") or [])
    out = []
    proxy = ctx.proxy_path()
    windows = None
    for i, t in enumerate(times):
        src = tl.out_to_src(t)
        if src is None:
            if windows is None:
                windows = _insert_spans(inserts, tl)
            got = _insert_frame(ctx, windows, t, i)
            if got is not None:
                out.append(got)
            continue
        dst = os.path.join(ctx.workdir, f"match_{i}_{t:.2f}.jpg")
        media.frame_at(proxy, src, dst)
        out.append(np.asarray(Image.open(dst).convert("RGB")))
    return out


def _insert_spans(inserts, tl):
    """[(program start, end, insert item)] of the spliced inserts."""
    from timeline import _ins_sort_key
    ordered = sorted(inserts or [], key=_ins_sort_key)
    return [(a, a + d, it) for it, (a, d) in zip(ordered, tl.insert_positions())]


def _insert_at(edl, t):
    """The spliced insert playing at program second ``t`` and its span, or None."""
    from timeline import Timeline
    inserts = edl.get("inserts") or []
    if not inserts:
        return None
    tl = Timeline(edl.get("keep") or [], inserts, edl.get("speed") or [])
    for a, b, it in _insert_spans(inserts, tl):
        if a - 1e-6 <= t < b + 1e-6:
            return a, b, it
    return None


def _insert_frame(ctx, windows, t, i):
    """The insert's own frame at program second ``t`` (RGB array), or None."""
    import numpy as np
    from PIL import Image
    import agent_tools
    for a, b, it in windows:
        if not (a - 1e-6 <= t <= b + 1e-6):
            continue
        get = it.get if isinstance(it, dict) else (lambda k, d=None: getattr(it, k, d))
        key = get("asset_key")
        asset, err = agent_tools._resolve_media_asset(
            ctx, key, ("video_clip", "image_ref", "original"))
        if err or not asset:
            return None
        local_t = 0.0
        if get("kind") != "image":
            local_t = float(get("source_start_s") or 0.0) + \
                max(0.0, t - a) * float(get("rate") or 1.0)
        pairs, _e = agent_tools._asset_frames(ctx, asset, [round(local_t, 3)],
                                              width=640, tag=f"match_ins{i}")
        if not pairs:
            return None
        return np.asarray(Image.open(pairs[0][1]).convert("RGB"))
    return None


def match_grade(ctx, hero_t=None, start=None, end=None, strength=1.0,
                method="mkl", to=None):
    import numpy as np
    import lutlib
    if str(to or "").strip().lower() == "angles":
        return level_angles(ctx, hero_t=hero_t, start=start, end=end,
                            strength=strength, method=method)
    if str(to or "").strip().lower() == "neutral" or \
            (hero_t is None and to is None):
        # #2177: matching to neutral grey is the measured white balance
        return neutralize_cast(ctx, start=start, end=end, strength=strength)
    edl, _v = _edl(ctx)
    if not getattr(ctx, "has_main_video", False):
        return _rejected("shot match needs the main video")
    try:
        s, e = _window(edl, start, end)
        # a matched section is a shot: its edges land ON the cut frames,
        # never a frame of the neighbouring shot in the matched colour
        s, e = _snap_to_cuts(edl, s, e, _fps(ctx))
        h = _num(hero_t, "hero_t")
    except ValueError as x:
        return _rejected(str(x))
    if method not in ("mkl", "reinhard"):
        method = "mkl"
    if s <= h < e:
        # #2745: the hero inside the section means "make this section look
        # like the hero": every angle / stretch in it is levelled to it
        return level_angles(ctx, hero_t=h, start=s, end=e,
                            strength=strength, method=method)
    prog = _program_s(edl)
    span = e - s
    tgt = _frames(ctx, edl, [s + span * (k + 0.5) / MATCH_FRAMES
                             for k in range(MATCH_FRAMES)])
    lo, hi = _shot_of(edl, h, prog)
    hero = _frames(ctx, edl, [min(hi - 0.01, max(lo, h + d))
                              for d in (-0.2, 0.0, 0.2)][:HERO_FRAMES])
    if not tgt or not hero:
        return _rejected("could not read frames to match")
    src_px = np.concatenate([f.reshape(-1, 3) for f in tgt])
    ref_px = np.concatenate([f.reshape(-1, 3) for f in hero])
    lut = lutlib.match_lut(src_px, ref_px, method=method,
                           limit=MATCH_LIMIT_LAB)
    before = _mean_lab_gap(src_px, ref_px)
    after = _mean_lab_gap(lutlib.apply(lut, src_px / 255.0) * 255.0, ref_px)
    text = lutlib.cube_text(lut, title=f"match {method} to {h:.2f}s")
    key = _store_lut(ctx, text, "match", {"hero_t": h, "method": method})
    item = {"id": _new_id(edl, "gw"), "type": "grade_window",
            "stage": "world", "start": s, "end": e,
            "lut": {"asset_key": key, "strength": float(strength
                                                       if strength is not None
                                                       else 1.0),
                    "origin": "match", "match_t": round(h, 2)},
            "device": "grade_shot_match"}
    gone = _unavailable("grade_window")
    if gone:
        return gone
    return _commit(ctx, [_upsert(item)], f"matched {s:g}-{e:g}s to the "
                   f"frame at {h:g}s ({method}; mean colour gap dE "
                   f"{before:.1f} -> {after:.1f})")


# ── level_angles (#2745) ────────────────────────────────────────────────
# A two-camera recital (p6664/p6665) kept its brighter, greyer second angle
# after match_grade: the index saw 3 shots in 9 minutes, so one section was
# matched by hand with one LUT. This measures the picture itself (angle_level)
# and levels every look in the window to the hero, section by section.

def _global_grade_chain(edl):
    """The film-wide grade the world-stage windows sit on (preset, then
    grade_custom), as the renderer emits it; '' when none."""
    try:
        import renderer
        fx = edl.get("effects") or {}
        parts = []
        g = fx.get("grade")
        if g and g in renderer.GRADE_FILTERS:
            parts.append(renderer.GRADE_FILTERS[g])
        if fx.get("grade_custom"):
            c = renderer.grade_custom_chain(fx["grade_custom"])
            if c:
                parts.append(c)
        return ",".join(parts)
    except Exception:  # noqa: BLE001 — measure the ungraded picture
        return ""


def _source_spans(tl, s, e):
    """[(src_a, src_b)] of the main footage playing in program [s, e)."""
    out = []
    for (a, b), off, L in zip(tl.segs, tl.offsets, tl.seg_out_len):
        lo, hi = max(s, off), min(e, off + L)
        if hi - lo <= 1e-3:
            continue
        sa, sb = tl.out_to_src(lo + 1e-4), tl.out_to_src(hi - 1e-4)
        if sa is not None and sb is not None and sb > sa:
            out.append((max(a, sa - 1e-4), min(b, sb + 1e-4)))
    return out


def _pick(seq, n):
    if len(seq) <= n:
        return list(seq)
    return [seq[int(round(i * (len(seq) - 1) / (n - 1)))] for i in range(n)]


def level_angles(ctx, hero_t=None, start=None, end=None, strength=1.0,
                 method="mkl"):
    """Level every look (camera angle, lighting stretch) in [start, end) to
    the hero's look: measured sections, one shot-match LUT per look."""
    import numpy as np
    import lutlib
    import angle_level as AL
    from timeline import Timeline
    from tools_ext import _write
    edl, _v = _edl(ctx)
    if not getattr(ctx, "has_main_video", False):
        return _rejected("levelling angles needs the main video")
    try:
        s, e = _window(edl, start, end)
        h = None if hero_t is None else _num(hero_t, "hero_t")
        st = 1.0 if strength is None else min(1.0, max(0.0, float(strength)))
    except (TypeError, ValueError) as x:
        return _rejected(str(x))
    if method not in ("mkl", "reinhard"):
        method = "mkl"
    gone = _unavailable("grade_window")
    if gone:
        return gone
    tl = Timeline(edl.get("keep") or [[0, ctx.duration]],
                  edl.get("inserts") or [], edl.get("speed") or [])
    spans = _source_spans(tl, s, e)
    if not spans:
        return ("NO CHANGE: no main footage plays in "
                f"{s:g}-{e:g}s (only inserts); match an insert with "
                "match_grade start/end/hero_t.")
    lo, hi = spans[0][0], spans[-1][1]
    step = max(AL.STEP_MIN_S, (hi - lo) / AL.SAMPLES_MAX)
    chain = _global_grade_chain(edl)
    proxy = ctx.proxy_path()
    try:
        times, frames = AL.sample(proxy, lo, hi, step, chain or None)
    except Exception as x:  # noqa: BLE001
        return _rejected(f"could not read the footage to measure it ({x})")
    keep_i = [i for i, t in enumerate(times)
              if any(a - 1e-6 <= t <= b + 1e-6 for a, b in spans)]
    if len(keep_i) < 2:
        return ("NO CHANGE: the window is too short to hold two looks; "
                "use match_grade with start/end outside the hero.")
    times = [times[i] for i in keep_i]
    frames = [frames[i] for i in keep_i]
    vecs = [AL.look_vector(f) for f in frames]
    labels, _c = AL.group_looks(vecs)
    runs = AL.runs_of(labels, times, step, vecs)
    lab = [0] * len(times)
    for k, i, j in runs:
        for x in range(i, j + 1):
            lab[x] = k
    looks = sorted(set(lab))
    cent = {k: np.mean([vecs[x] for x in range(len(lab)) if lab[x] == k],
                       axis=0) for k in looks}
    if h is not None:
        hs = tl.out_to_src(min(max(h, 0.0), _program_s(edl) - 1e-3))
        if hs is None:
            hs = times[0]
        hero = lab[int(np.argmin([abs(t - hs) for t in times]))]
    else:
        hero = max(looks, key=lambda k: lab.count(k))
    hero_idx = [x for x in range(len(lab)) if lab[x] == hero]
    ref_px = np.concatenate([frames[x].reshape(-1, 3)
                             for x in _pick(hero_idx, AL.LUT_FRAMES)])
    # source edges of each run, refined on the native frames
    edges = []
    for r in range(len(runs) - 1):
        a = times[runs[r][2]] - 0.5 * step
        b = times[runs[r + 1][1]] + 0.5 * step
        t, hard, span = AL.refine_transition(proxy, max(lo, a), min(hi, b),
                                             chain or None)
        edges.append((t, hard, span))
    fps = _fps(ctx)

    def soft_span(edge):
        # (first, last) of the dissolve, read off the native frames; one
        # too gradual to locate gets the old 1 s, centred on the edge
        t_, _h, (a_, b_) = edge
        if b_ - a_ < 1.0 / fps:
            half = 0.5 * AL.SOFT_RAMP_S
            a_, b_ = t_ - half, t_ + half
        n_ = max(1, min(48, int(round((b_ - a_) * fps))))
        return a_, a_ + n_ / fps, n_
    # fit one LUT per look that is off the hero
    luts, lines = {}, []
    names = {k: chr(ord("A") + n) for n, k in enumerate(
        sorted(looks, key=lambda k: (k != hero, runs_first(runs, k))))}
    for k in looks:
        if k == hero:
            continue
        gap = AL.look_distance(cent[k], cent[hero])
        if float(cent[k][2]) < AL.BLACK_P90:
            # p6665 replay: the black ending (luma p50 4) was "levelled" to
            # grey L 24; a fade or black frames is the film's own punctuation
            lines.append(f"look {names[k]}: near black (a fade or black "
                         "frames), left as is")
            continue
        if gap < AL.MIN_GAP:
            lines.append(f"look {names[k]}: already within {gap:.1f} of the "
                         "hero, left as is")
            continue
        idx = [x for x in range(len(lab)) if lab[x] == k]
        src_px = np.concatenate([frames[x].reshape(-1, 3)
                                 for x in _pick(idx, AL.LUT_FRAMES)])
        lut = AL.level_lut(src_px, ref_px)
        after = lutlib.apply(lut, src_px / 255.0) * 255.0
        av = AL.look_vector(np.clip(after, 0, 255).astype(np.uint8))
        bv = AL.look_vector(src_px.astype(np.uint8))
        hv = AL.look_vector(ref_px.astype(np.uint8))
        text = lutlib.cube_text(lut, title=f"level look {names[k]} to hero")
        key = _store_lut(ctx, text, "match", {"level": names[k],
                                              "method": "level"})
        luts[k] = key
        lines.append(
            f"look {names[k]}: gap {gap:.1f} -> {AL.look_distance(av, hv):.1f}"
            f" (luma p10/p50/p90 {bv[0]:.0f}/{bv[1]:.0f}/{bv[2]:.0f} -> "
            f"{av[0]:.0f}/{av[1]:.0f}/{av[2]:.0f}, hero {hv[0]:.0f}/"
            f"{hv[1]:.0f}/{hv[2]:.0f}; chroma {bv[3]:.1f} -> {av[3]:.1f}, "
            f"hero {hv[3]:.1f})")
    # a second pass replaces the first; earlier shot matches in the window
    # are replaced too (they were measured on a guess of where angles play)
    ops, replaced, kept_other = [], [], []
    used = {str(i.get("id")) for i in edl.get("fx") or []
            if isinstance(i, dict)}
    for it in edl.get("fx") or []:
        if not isinstance(it, dict) or it.get("type") != "grade_window":
            continue
        if not (float(it.get("start", 0)) < e and float(it.get("end", 0)) > s):
            continue
        iid = str(it.get("id", ""))
        origin = ((it.get("lut") or {}).get("origin")
                  if isinstance(it.get("lut"), dict) else None)
        if iid.startswith("gwa") or (origin == "match"
                                     and not iid.startswith("gwn")):
            ops.append(_write.remove_fx(iid))
            used.discard(iid)
            replaced.append(iid)
        else:
            kept_other.append(f"{iid} ({float(it.get('start', 0)):g}-"
                              f"{float(it.get('end', 0)):g}s)")
    n, wins = 0, []
    for r, (k, i, j) in enumerate(runs):
        if k not in luts:
            continue
        soft_in = r > 0 and not edges[r - 1][1]
        soft_out = r < len(runs) - 1 and not edges[r][1]
        rin = rout = 0
        # a hard cut: the window starts ON the cut frame. A dissolve: the
        # window covers it and its ramp runs across it, so the level
        # follows the mix instead of arriving after it (q1208 req3 flashes)
        if r == 0:
            a = lo
        elif soft_in:
            a, _b, rin = soft_span(edges[r - 1])
            a = max(lo, a)
        else:
            a = edges[r - 1][0]
        if r == len(runs) - 1:
            b = hi
        elif soft_out:
            _a, b, rout = soft_span(edges[r])
            b = min(hi, b)
        else:
            b = edges[r][0]
        # a short section between two dissolves: both ramps share its
        # frames (p6694 proxy, 9 Dec: 48 + 48 ramp frames on a 1.6 s
        # section were refused by the schema and nothing was levelled)
        room = max(0, int(round((b - a) * fps)) - 1)
        if rin + rout > room:
            k_ = room / float(rin + rout)
            rin, rout = int(rin * k_), int(rout * k_)
        pieces = tl.span_to_out(a, b)
        for pi, (pa, pb) in enumerate(pieces):
            pa, pb = max(pa, s), min(pb, e)
            if pb - pa < 0.05:
                continue
            n += 1
            gid = f"gwa{n}"
            while gid in used:
                n += 1
                gid = f"gwa{n}"
            used.add(gid)
            item = {"id": gid, "type": "grade_window", "stage": "world",
                    "start": round(pa, 2), "end": round(pb, 2),
                    "lut": {"asset_key": luts[k], "strength": st,
                            "origin": "match"},
                    "device": "grade_shot_match"}
            if soft_in and pi == 0:
                item["ramp_in_f"] = rin
            if soft_out and pi == len(pieces) - 1:
                item["ramp_out_f"] = rout
            ops.append(_upsert(item))
            wins.append(f"{gid} {names[k]} {pa:.2f}-{pb:.2f}s")
    hero_s = len(hero_idx) * step
    head = (f"Measured {len(times)} samples of {s:g}-{e:g}s: {len(looks)} "
            f"look(s), {len(runs)} section(s); hero = look {names[hero]} "
            f"(~{hero_s:.0f}s on screen). " + "; ".join(lines))
    if not wins and not replaced:
        return "NO CHANGE: " + head
    out = _commit(ctx, ops, f"levelled {len(luts)} look(s) to the hero over "
                  f"{s:g}-{e:g}s in {len(wins)} section window(s)")
    out += "\n" + head
    if wins:
        out += "\nWindows (edges on the measured camera cuts): " + \
            ", ".join(wins[:40]) + (" ..." if len(wins) > 40 else "")
    if replaced:
        out += "\nReplaced earlier shot matches: " + ", ".join(replaced)
    if kept_other:
        out += ("\nOther grade windows still apply on top: "
                + ", ".join(kept_other)
                + " (remove them if they were attempts to even the angles)")
    return out


def runs_first(runs, k):
    """The first sample index where look ``k`` plays (names looks A, B, ...
    in order of appearance, the hero first)."""
    return min([i for kk, i, _j in runs if kk == k] or [0])


# ── neutralize_cast (#2177) ──────────────────────────────────────────────
# "Remove the yellow tint" took 114 calls and 75 minutes of guessed colour
# chains on p6576 and ended grey-green: nothing measured the cast. This
# measures it per shot (inserts included) on the picture's near-neutral
# pixels and bakes the white balance that brings them to grey.

NEUTRAL_FRAMES = 4
NEUTRAL_SHARE = 0.35          # the least-chromatic share of a shot's pixels
NEUTRAL_GAIN = (0.6, 1.6)     # per-channel balance limits
NEUTRAL_MIN_SHOT = 0.5


def _neutral_sections(edl, s, e):
    """[(a, b)] program spans of the shots in [s, e): cut to cut, every
    spliced insert its own section."""
    from timeline import Timeline
    inserts = edl.get("inserts") or []
    try:
        tl = Timeline(edl.get("keep") or [], inserts, edl.get("speed") or [])
        edges = {float(o) for o in tl.offsets}
        for a, b, _it in _insert_spans(inserts, tl):
            edges |= {float(a), float(b)}
    except Exception:  # noqa: BLE001 - one section
        edges = set()
    cuts = sorted(x for x in edges if s + 1e-6 < x < e - 1e-6)
    spans, a = [], s
    for c in cuts + [e]:
        if c - a >= NEUTRAL_MIN_SHOT or not spans:
            spans.append([a, c])
        else:
            spans[-1][1] = c
        a = c
    if len(spans) > 1 and spans[-1][1] - spans[-1][0] < NEUTRAL_MIN_SHOT:
        spans[-2][1] = spans.pop()[1]
    return [(round(a, 3), round(b, 3)) for a, b in spans]


def neutral_cast(rgb):
    """(a*, b*) of the cast and the near-neutral pixel set's linear RGB mean,
    measured on ``rgb`` (N x 3, 0-255): a gray-world estimate over the
    least-chromatic share of mid-tone pixels, re-centred twice on the
    current estimate so saturated objects never vote."""
    import numpy as np
    import lutlib
    px = np.asarray(rgb, float).reshape(-1, 3) / 255.0
    lab = lutlib.rgb_to_lab(px)
    mid = (lab[:, 0] > 18) & (lab[:, 0] < 96) & (px.max(axis=1) < 0.985)
    if mid.sum() < 200:
        mid = np.ones(len(px), bool)
    lab, px = lab[mid], px[mid]
    ca, cb = float(np.median(lab[:, 1])), float(np.median(lab[:, 2]))
    keep = np.ones(len(px), bool)
    for _ in range(3):
        d = np.hypot(lab[:, 1] - ca, lab[:, 2] - cb)
        keep = d <= np.quantile(d, NEUTRAL_SHARE)
        ca, cb = float(lab[keep, 1].mean()), float(lab[keep, 2].mean())
    lin = lutlib.srgb_to_linear(px[keep]).mean(axis=0)
    return ca, cb, lin


def balance_lut(lin_mean, strength=1.0):
    """A white-balance cube: per-channel linear gains that bring the
    measured neutral to grey at its own luminance (von Kries)."""
    import numpy as np
    import lutlib
    m = np.maximum(np.asarray(lin_mean, float), 1e-4)
    y = 0.2126 * m[0] + 0.7152 * m[1] + 0.0722 * m[2]
    gains = np.clip(y / m, *NEUTRAL_GAIN)
    gains = 1.0 + (gains - 1.0) * float(strength)
    ident = lutlib.identity()
    lin = lutlib.srgb_to_linear(ident.table.astype(np.float64))
    out = lutlib.linear_to_srgb(np.clip(lin * gains, 0.0, 1.0))
    return lutlib.Lut(out, title="neutral balance"), gains


def neutralize_cast(ctx, start=None, end=None, strength=1.0):
    """Measure the colour cast of every shot in [start, end) (inserts
    included) and set each shot's white balance from its own neutral."""
    import numpy as np
    import lutlib
    from tools_ext import _write
    edl, _v = _edl(ctx)
    try:
        s, e = _window(edl, start, end)
        st = 1.0 if strength is None else min(1.0, max(0.0, float(strength)))
    except (TypeError, ValueError) as x:
        return _rejected(str(x))
    gone = _unavailable("grade_window")
    if gone:
        return gone
    ops, lines, used = [], [], {str(i.get("id")) for i in edl.get("fx") or []
                                if isinstance(i, dict)}
    # a second pass replaces the first, never stacks on it
    for it in edl.get("fx") or []:
        if isinstance(it, dict) and str(it.get("id", "")).startswith("gwn") and \
                float(it.get("start", 0)) < e and float(it.get("end", 0)) > s:
            ops.append(_write.remove_fx(it["id"]))
            used.discard(str(it["id"]))
    n = 0
    for a, b in _neutral_sections(edl, s, e):
        span = b - a
        frames = _frames(ctx, edl, [a + span * (k + 0.5) / NEUTRAL_FRAMES
                                    for k in range(NEUTRAL_FRAMES)])
        if not frames:
            lines.append(f"{a:g}-{b:g}s: no frames could be read, left as is")
            continue
        px = np.concatenate([f.reshape(-1, 3) for f in frames])
        ca, cb, lin = neutral_cast(px)
        lut, gains = balance_lut(lin, st)
        after = lutlib.apply(lut, px / 255.0) * 255.0
        ca2, cb2, _l = neutral_cast(after)
        key = _store_lut(ctx, lutlib.cube_text(lut, title="neutral balance"),
                         "neutral", {"cast_ab": [round(ca, 2), round(cb, 2)]})
        n += 1
        gid = f"gwn{n}"
        while gid in used:
            n += 1
            gid = f"gwn{n}"
        used.add(gid)
        ops.append(_upsert({
            "id": gid, "type": "grade_window", "stage": "world",
            "start": a, "end": b,
            "lut": {"asset_key": key, "strength": 1.0, "origin": "match"},
            # the shot-match card: matching each shot to neutral grey
            "device": "grade_shot_match"}))
        lines.append(f"{a:g}-{b:g}s [{gid}]: cast a*{ca:+.1f} b*{cb:+.1f} -> "
                     f"a*{ca2:+.1f} b*{cb2:+.1f} (gains R{gains[0]:.2f} "
                     f"G{gains[1]:.2f} B{gains[2]:.2f})")
    if not any(o for o in ops):
        return "NO CHANGE: " + "; ".join(lines)
    return _commit(ctx, ops, f"neutral white balance on {n} shot(s) "
                   f"{s:g}-{e:g}s") + "\nMeasured (b*>0 is yellow, a*>0 "\
        "magenta; 0 is neutral): " + "; ".join(lines)


def _shot_of(edl, t, prog):
    """[a, b) program seconds of the shot holding ``t`` (cut to cut): the
    hero's samples never reach into the next camera."""
    try:
        from timeline import Timeline
        tl = Timeline(edl.get("keep") or [], edl.get("inserts") or [],
                      edl.get("speed") or [])
        edges = sorted({0.0, float(prog)} |
                       {float(o) for o in tl.offsets[1:]})
    except Exception:  # noqa: BLE001
        return 0.0, float(prog)
    a = max([x for x in edges if x <= t] or [0.0])
    b = min([x for x in edges if x > t] or [float(prog)])
    return a, b


def _mean_lab_gap(a, b):
    import numpy as np
    import lutlib
    la = lutlib.rgb_to_lab(np.asarray(a, float).reshape(-1, 3) / 255.0)
    lb = lutlib.rgb_to_lab(np.asarray(b, float).reshape(-1, 3) / 255.0)
    return float(lutlib.delta_e2000(la.mean(axis=0), lb.mean(axis=0)))


# ── add_finish ──────────────────────────────────────────────────────────

def add_finish(ctx, kind, start=None, end=None, strength=None, scale=None,
               palette=None, matte_weighted=False, region=None, stage=None,
               origin=None, direction=None, ramp_in_f=None, ramp_out_f=None,
               id=None):
    edl, _v = _edl(ctx)
    kind = str(kind or "").strip().lower()
    if kind not in FINISH_KINDS:
        return _rejected("kind is one of " + ", ".join(FINISH_KINDS))
    try:
        s, e = _window(edl, start, end)
        s, e = _snap_to_cuts(edl, s, e, _fps(ctx))
        region = _obj(region, "region")
    except ValueError as x:
        return _rejected(str(x))
    item = {"id": id or _new_id(edl, f"fi_{kind}_"), "type": "finish",
            "stage": stage or "pre_captions", "start": s, "end": e,
            "kind": kind, "strength": strength, "scale": scale,
            "palette": palette, "matte_weighted": bool(matte_weighted),
            "region": region, "origin": origin, "direction": direction,
            "ramp_in_f": ramp_in_f or 0, "ramp_out_f": ramp_out_f or 0,
            "device": f"finish_{kind}"}
    gone = _unavailable("finish")
    if gone:
        return gone
    return _commit(ctx, [_upsert(item)], f"{kind} finish {item['id']} "
                   f"{s:g}-{e:g}s")


# ── make_variant_set ────────────────────────────────────────────────────

def make_variant_set(ctx, t, kinds=None):
    import variants
    edl, _v = _edl(ctx)
    if not getattr(ctx, "has_main_video", False):
        return _rejected("variants are made from the main video")
    try:
        pt = _num(t, "t")
        ks = variants.check_kinds(kinds)
    except ValueError as x:
        return _rejected(str(x))
    from timeline import Timeline
    tl = Timeline(edl.get("keep") or [[0, ctx.duration]],
                  edl.get("inserts") or [], edl.get("speed") or [])
    src = tl.out_to_src(min(max(0.0, pt), max(0.0, _program_s(edl) - 0.01)))
    if src is None:
        return _rejected(f"{pt:g}s is not on the main video (an insert?)")
    try:
        keys = variants.make_variant_set(ctx, src, ks)
    except ValueError as x:
        return _rejected(str(x))
    except Exception as x:  # noqa: BLE001
        return f"FAILED: could not make the variants ({str(x)[:200]})"
    st = getattr(ctx, "_last_variant_stats", {}) or {}
    lines = [f"Made {len(keys)} registered variant stills of the frame at "
             f"{pt:g}s (source {src:.2f}s, {st.get('origin', 'proxy')} "
             f"frame, {st.get('W')}x{st.get('H')}):"]
    lines += [f"  {k}: {key}" for k, key in zip(ks, keys)]
    lines.append("Project images, registered pixel for pixel: a strobe "
                 "or a fill names them by asset_key. Nothing was placed.")
    return "\n".join(lines)


# ── remove_finish ───────────────────────────────────────────────────────

def remove_finish(ctx, ids):
    from tools_ext import _write
    edl, _v = _edl(ctx)
    if isinstance(ids, str):
        ids = [i.strip() for i in ids.split(",") if i.strip()]
    ids = list(dict.fromkeys(str(i) for i in ids or []))
    if not ids:
        return _rejected("name the ids to remove")
    from tools_ext._write import removal_targets
    current = [i["id"] for i in edl.get("fx") or [] if i.get("type") in ("grade_window", "finish")]
    # An id that names another fx item (an accent, a cutaway) is said to be
    # that item, not "already absent": it is still in the film.
    other = {str(i.get("id")): str(i.get("type") or "item") for i in edl.get("fx") or []
             if i.get("type") not in ("grade_window", "finish")}
    misnamed = [i for i in ids if i in other]
    wrong = " ".join(f"{i} is a {other[i]}, not a grade window or finish; it stays."
                     for i in misnamed)
    rest = [i for i in ids if i not in other]
    ids, note = removal_targets(rest, current, "finish") if rest else ([], "")
    note = " ".join(x for x in (wrong, note) if x)
    if not ids:
        return note
    return _commit(ctx, [_write.remove_fx(i) for i in ids],
                   f"removed {', '.join(ids)}") + (" " + note if note else "")


# ── registration ────────────────────────────────────────────────────────

_T = {"type": "number"}
_S = {"type": "number", "description": "program s"}
_RAMP = {"type": "integer", "description": "frames 0-48"}
_REGION = {"type": "object", "description": "FxRegion: {shape: rect|"
           "ellipse|polygon|glyph|face|card, box|points|ref}"}

TOOL_SPECS = {
    "set_grade_window": (
        set_grade_window,
        "Grade a section of the program [start, end): saturation (0 = "
        "mono), ev, contrast, temperature, tint, split_tone {shadows, "
        "highlights, balance}, protect [skin, brand] (those colours keep "
        "their source chroma). ramp_in_f / ramp_out_f ease it over whole "
        "frames: mono until a drop that lands IN colour = end on the drop "
        "frame with ramp_out_f 3. Optional region (FxRegion). Pass id to "
        "replace one. Bit-exact outside the window.",
        {"start": _S, "end": _S, "saturation": _T, "ev": _T, "contrast": _T,
         "temperature": _T, "tint": _T,
         "split_tone": {"type": "object"},
         "protect": {"type": "array", "items": {"type": "string",
                                                "enum": ["skin", "brand"]}},
         "ramp_in_f": _RAMP, "ramp_out_f": _RAMP, "region": _REGION,
         "stage": {"type": "string", "enum": ["world", "screen"]},
         "id": {"type": "string"}}),
    "isolate_colour": (
        isolate_colour,
        "Keep one colour and send the rest of the picture to mono. "
        "keep='hue' keeps that hue everywhere (hue 'auto' = the subject's "
        "dominant colour, solved now; or #rrggbb); keep='subject' keeps the "
        "person in colour and 'both' the person plus the hue (subject "
        "effects). keep_skin keeps faces natural. Window defaults to the "
        "whole program.",
        {"hue": {"type": "string"}, "keep": {"type": "string",
                                             "enum": ["hue", "subject",
                                                      "both"]},
         "start": _S, "end": _S, "tolerance": _T, "softness": _T,
         "keep_skin": {"type": "boolean"}}),
    "import_lut": (
        import_lut,
        "Apply a .cube LUT (up to 65^3, validated) from a project asset "
        "or a URL over [start, end) at strength 0-1.",
        {"asset_key": {"type": "string"}, "url": {"type": "string"},
         "start": _S, "end": _S, "strength": _T}),
    "match_grade": (
        match_grade,
        "Match the colour of section [start, end) to the hero frame at "
        "hero_t (outside it): a shot-match LUT (mkl or reinhard) baked to "
        "33^3. Reports the colour gap before and after. to='neutral' (no "
        "hero_t) removes a colour cast (a yellow/green tint) instead: each "
        "shot, inserts included, gets the white balance measured from its "
        "own near-neutral pixels, with the cast before and after. "
        "to='angles' (or hero_t inside [start, end)) evens out camera "
        "angles and off-exposure stretches: it measures the picture every "
        "second or so, finds each look (an angle, a lighting state) and "
        "its sections with edges on the real camera cuts, and levels every "
        "look to the hero's (hero_t, else the look on screen longest), "
        "with each look's luma and chroma before and after. Use it when "
        "the shot list does not show where angles change.",
        {"hero_t": _S, "start": _S, "end": _S, "strength": _T,
         "method": {"type": "string", "enum": ["mkl", "reinhard"]},
         "to": {"type": "string", "enum": ["hero", "neutral", "angles"]}}),
    "add_finish": (
        add_finish,
        "A picture finish over [start, end): lcd/crt/led re-photography, "
        "halftone, xerox, band_tear, film, or a live variant (thermal, "
        "xray, blueprint, line_art, solarise, posterise, kaleidoscope, "
        "pixel_stretch, night_vision). Variants are metaphors (mechanism, "
        "inside the body, data), never decoration. matte_weighted makes "
        "the person hot (thermal) or clips the X-ray to them. stage "
        "over_type finishes the type too. Short luminance flips count as "
        "flashes.",
        {"kind": {"type": "string", "enum": list(FINISH_KINDS)},
         "start": _S, "end": _S, "strength": _T, "scale": _T,
         "palette": {"type": "string"}, "matte_weighted": {"type":
                                                           "boolean"},
         "region": _REGION,
         "stage": {"type": "string", "enum": ["world", "screen",
                                              "pre_captions", "over_type"]},
         "origin": _T, "direction": {"type": "string",
                                     "enum": ["left", "right", "up",
                                              "down"]},
         "ramp_in_f": _RAMP, "ramp_out_f": _RAMP, "id": {"type": "string"}}),
    "make_variant_set": (
        make_variant_set,
        "Registered variant STILLS of the main video's frame at program "
        "second t (default photo, negative, line, blueprint, thermal; also "
        "xray, solarise, posterise, kaleidoscope, pixel_stretch, "
        "night_vision, halftone; up to 6) as project images for a strobe "
        "or a fill. Places nothing.",
        {"t": _S, "kinds": {"type": "array", "items": {"type": "string"}}}),
    "remove_finish": (
        remove_finish,
        "Remove grade windows and finishes by id.",
        {"ids": {"type": "array", "items": {"type": "string"}}}),
}

REQUIRED_ARGS = {"add_finish": ["kind"],
                 "make_variant_set": ["t"], "remove_finish": ["ids"]}
WRITE_TOOLS = {"set_grade_window", "isolate_colour", "import_lut",
               "match_grade", "add_finish", "remove_finish"}
COMPACT = {
    "set_grade_window": "Grade [start,end): saturation 0=mono, ev, "
                        "contrast, temperature, tint, split_tone, protect "
                        "[skin,brand]; ramp_out_f 3 + end on a drop = "
                        "colour lands on it.",
    "isolate_colour": "Keep one colour, rest mono: keep hue|subject|both, "
                      "hue auto|#rrggbb.",
    "add_finish": "Finish [start,end): lcd crt led halftone xerox "
                  "band_tear film thermal xray blueprint line_art solarise "
                  "posterise kaleidoscope pixel_stretch night_vision. "
                  "Metaphor, not decoration.",
    "make_variant_set": "Registered variant stills of the frame at t "
                        "(photo negative line blueprint thermal ...) for "
                        "strobes; places nothing.",
}
