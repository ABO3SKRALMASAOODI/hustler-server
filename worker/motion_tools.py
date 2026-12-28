"""Editor tools for browser-rendered motion design and the built-in SFX kit.

Registered in agent_tools.TOOLS (and therefore exposed over MCP). Kept in
their own module so agent_tools does not grow further; agent_tools is
imported lazily to avoid an import cycle.

Design principles for these tools:
- One call places a finished, premium composition (a library template with
  meaningful defaults) and, by default, its synced sound cues from the kit.
- Every write proves the composition renders (a quarter-scale probe of a few
  frames) so script errors or empty output are rejected at write time, not
  discovered in a failed render.
- Owned sound cues follow their graphic: moving or removing the graphic
  moves or removes its cues.
"""

import json
import os
import re
import tempfile

import band_type
import caption_carry
import caption_place
import config  # noqa: F401  (kept for parity with other tool modules)
import db as dbx
import keepout
import motion_engine
import motion_layer
import motion_look
import motion_templates
import sfx_mix
import sound_library
import storage
from schemas import subject_matte_geom

_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,40}$")
LAYERS = ("above_captions", "below_captions", "behind_subject")
BEHIND_MIN_S = 0.4
# The shared subject measurement's refusals, worded for a graphic
# (agent_tools._measure_subject_matte; its defaults speak about words).
_BEHIND_WORDS = {
    "clip_alt": "place the graphic on layer='above_captions' over the clip",
    "subject": "the graphic",
    "span": "its start/end window",
    "claim": "the motion graphic was added",
    "refuse_alt": ("The same graphic on layer='above_captions' (or "
                   "'below_captions') always works — offer that and say "
                   "plainly why the behind version will not."),
}


def _at():
    import agent_tools
    return agent_tools


def _program_duration(edl):
    from schemas import program_duration
    return float(program_duration(edl))


def _canvas_size(ctx, edl):
    import renderer
    if edl.get("canvas"):
        return int(edl["canvas"]["width"]), int(edl["canvas"]["height"])
    video = (getattr(ctx, "index", None) or {}).get("video") or {}
    return renderer.frame_dims(int(video.get("width") or 1920),
                               int(video.get("height") or 1080),
                               (edl.get("frame") or {}).get("ratio", "source"),
                               delivery=True)


def _box_in_fractions(ctx, edl, box):
    """(box, note): a box is [x0, y0, x1, y1] FRACTIONS of the frame; one
    given in pixels (every value past 1.5) is divided by the output frame
    instead of clamping to an empty box. The owner's Zuckerberg run (s23,
    project 3629 v15): box [50, 1030, 1030, 1290] for an html payoff was
    refused "motion[3].box is empty"."""
    try:
        vals = [float(v) for v in box]
    except (TypeError, ValueError):
        return box, ""
    if len(vals) != 4 or max(vals) <= 1.5:
        return box, ""
    W, H = _canvas_size(ctx, edl)
    frac = [round(min(max(v / d, 0.0), 1.0), 4)
            for v, d in zip(vals, (W, H, W, H))]
    return frac, (f"\nBOX: {[round(v, 1) for v in vals]} read as pixels of the "
                  f"{W}x{H} frame and stored as fractions {frac} (box takes 0-1 "
                  "fractions).")


# ── Sound library (real recordings approved by the owner) ─────────────────

SOUND_PREFIX = sound_library.REF_PREFIX
LIBRARY_LISTING_MAX = 40          # an unfiltered listing longer than this names the roles instead of every row


def sound_search(query, limit=6):
    """Approved library sounds matching the query words (deterministic)."""
    return [{"id": SOUND_PREFIX + r["id"], "role": r["role"], "duration_s": r["duration_s"],
             "use": r["use"], "gain_db": r["gain_db"]} for r in sound_library.search(query, limit)]


def ensure_library_asset(ctx, sound_id):
    """Project storage key for an approved library sound, uploading once."""
    row = sound_library.get(sound_id)
    if not row:
        raise ValueError(f"unknown sound '{sound_id}'. Library: "
                         f"{', '.join(r['id'] for r in sound_library.playable())}")
    local = sound_library.path(sound_id)
    key = sound_library.asset_key(ctx.project_id, sound_id)
    existing = ctx.db.run(dbx.asset_by_key, ctx.project_id, key)
    if existing:
        return key
    try:
        present = storage.exists(key)
    except Exception:
        present = False
    if not present:
        storage.upload_file(local, key, "audio/flac")
    ctx.db.run(dbx.insert_asset, ctx.project_id, "music", key,
               bytes_=os.path.getsize(local), duration_s=row["duration_s"],
               meta={"filename": row["file"], "source": "valmera-sound-library",
                     "source_url": row["source_url"], "author": row["author"],
                     "license": row["license"],
                     "license_note": ("CC0 1.0 real recording from Freesound — no attribution required"
                                      if str(row.get("license") or "").startswith("CC0") else
                                      f"{row.get('license')} real recording — royalty-free, no attribution required"),
                     "caption": row["use"], "library_sound": sound_id, "role": row["role"]})
    return key


def resolve_library_reference(ctx, storage_key):
    """(sound_dict, error) for a 'sound:<id>' reference; (None, None) otherwise."""
    if not isinstance(storage_key, str) or not storage_key.startswith(SOUND_PREFIX):
        return None, None
    sound_id = storage_key[len(SOUND_PREFIX):].strip()
    asked = sound_id
    sound_id = sound_library.resolve(sound_id) or sound_id     # a flagged recording plays its nearest clean one
    try:
        key = ensure_library_asset(ctx, sound_id)
    except ValueError as e:
        return None, f"REJECTED: {e}"
    except Exception as e:  # noqa: BLE001
        return None, (f"Could not prepare the library sound ({str(e)[:160]}). Try again; "
                      "do NOT claim a sound was added.")
    row = sound_library.get(sound_id)
    out = {"name": f"{sound_id} (Valmera sound library)", "duration_s": row["duration_s"],
           "library": True, "storage_key": key, "gain_db": row["gain_db"],
           "sound_id": sound_id}
    if asked != sound_id:
        out["replaced"] = asked
        out["note"] = (f"{asked} is retired from the library (measured: "
                       f"{', '.join(sound_library._filter().why(asked)) or 'flagged'}); its nearest clean "
                       f"recording, {sound_id}, plays instead.")
    return out, None


# The way to a sound the library lacks while web sounds are on (#916).
WEB_SOUND_ROUTE = (
    "search_sfx(query='{query}') finds a real recording online (commercial-use "
    "licence, terms per hit); fetch_sfx downloads the pick and add_sfx places it. "
    "Never tell the user a sound they asked for does not exist before searching.")


SOUND_POLICY = (
    "Sound effects are optional, never rules: restraint is the default and zero is a fine "
    "answer — a podcast or talking short carries zero by default and at most 1-2. Use one "
    "like a professional editor, only where something meaningful happens ON SCREEN within "
    "~50 ms of its hit — a designed graphic landing, a real section change or B-roll entry, "
    "the payoff, or a real-world action shown (shutter on a photo being taken, typing under "
    "typed text, a click on a button press, a cash register on a payment shown). Never on "
    "captions, on ordinary cuts inside a conversation, or as a sound per landing or "
    "transition; never a reflexive opening whoosh; never a bright sound (ding, pop, click, "
    "shutter) on the onset of a payoff or emphasis word; never a literal pun on the spoken "
    "word (a shutter on 'pictures', a cash register on 'money' with nothing on screen "
    "showing it). Elsewhere at most about one sound every 4-5 s (a ceiling, usually far "
    "fewer), never the same sound twice within ~3 s. Match the material, keep one family "
    "per short and place the peak on the visual frame; leave gain_db unset and add_sfx "
    "levels the recording against the measured voice at its hit (whoosh/swish ~8 dB under, "
    "ding/pop/click/tick/shutter ~10 under, typing 14 under, an impact louder only below "
    "150 Hz).")


def list_sound_library(ctx, role=None):
    rows = sound_library.playable(role or None)       # a flagged recording is never listed (sfx_filter)
    if not rows and role and sound_library.catalog(role):
        # a role whose every recording is flagged: its nearest clean recordings answer for it
        alts = {sound_library.resolve(r["id"]) for r in sound_library.catalog(role)} - {None}
        rows = [sound_library.get(a) for a in sorted(alts) if sound_library.get(a)]
    if not rows and role:
        # A described sound ("crowd cheer") is matched against the library's
        # uses. One it lacks is found as a real recording online while web
        # sounds are on (owner, 13 Nov 2026: no owner audition, real
        # recordings only; #916: "the sound library has none" refused a
        # laughter track, ocean waves and birds). With web sounds switched
        # off it is filed for the owner instead.
        rows = sound_library.search(role)
        if not rows:
            import sfx_search
            if sfx_search.available():
                return (f"No library recording matches '{role}'. "
                        + WEB_SOUND_ROUTE.format(query=role))
            import sound_requests
            rid = sound_requests.file(ctx, role, purpose="no approved sound matched")
            return (f"No approved sound matches '{role}'. Place none and tell the user in "
                    "one clause: " + sound_requests.decline_clause(role, rid))
    if not rows:
        return "The sound library is empty on this deployment."
    more = ""
    if not role and len(rows) > LIBRARY_LISTING_MAX:
        # the whole library is long: the first library in full, then each role's count (list a role for its rows)
        counts = {}
        for r in rows:
            if r.get("reference"):
                counts[r["role"]] = counts.get(r["role"], 0) + 1
        rows = [r for r in rows if not r.get("reference")]
        more = ("\nMore recordings by role (list_sound_library(role='<role>') lists them): "
                + ", ".join(f"{k} +{n}" for k, n in sorted(counts.items())) + ".")
    import sfx_search
    if sfx_search.available():
        more += ("\nA sound the user asks for that is not listed here (an ambience, a "
                 "laugh, a crowd, an animal): " + WEB_SOUND_ROUTE.format(query="<its physical name>"))
    return ("Valmera sound library — real recordings, approved by ear or by match to the reference films "
            "(royalty-free, no attribution). "
            "Place with add_sfx(storage_key='sound:<id>', at=<program second it should HIT>) "
            "and gain_db unset: the tool starts each recording early by its measured peak "
            "(typing starts at `at`), stops long tails at their measured end and levels it "
            "against the measured voice at its hit.\n"
            + SOUND_POLICY + "\n" + "\n".join("- " + sound_library.describe(r) for r in rows) + more)


# ── motion graphics ───────────────────────────────────────────────────────

# list_motion_templates is a pure read: one implementation in read_tools,
# shared with the backend's MCP fast path.
from read_tools import list_motion_templates  # noqa: E402,F401


_JS_FLOAT = re.compile(r"\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)")


def _js_float(value):
    """Number the way the templates read it (JavaScript parseFloat after the first
    ',' becomes '.'): '1.2s' -> 1.2, '2,25' -> 2.25, '' / 'soon' / None -> None."""
    if value is None or isinstance(value, bool):
        return None
    m = _JS_FLOAT.match(str(value).replace(",", ".", 1))
    if not m:
        return None
    v = float(m.group(1))
    return v if v == v and abs(v) != float("inf") else None


def _cue_applies(cue, params):
    """A cue's optional "when" ({param: value or [values]}) gates it on the
    item's params, e.g. a kick only for the 'slam' entrance."""
    cond = cue.get("when")
    if not isinstance(cond, dict):
        return True
    for key, want in cond.items():
        if params.get(key) not in (want if isinstance(want, list) else [want]):
            return False
    return True


def _text_len(params, name):
    v = params.get(name)
    return len(v.strip()) if isinstance(v, str) else 0


def _cue_dur(cue, params):
    """Seconds the sound may play (None = its full length). "dur" is a number,
    or {"param", "rate", "min", "max"}: the typing time of a text param at
    `rate` characters per second, clamped."""
    d = cue.get("dur")
    if d is None:
        return None
    if isinstance(d, dict):
        n = _text_len(params, d.get("param"))
        rate = d.get("rate")
        if isinstance(rate, str):
            rate = params.get(rate)
        try:
            v = n / float(rate) if n and float(rate or 0) > 0 else float(d.get("min", 0.3))
            v = min(max(v, float(d.get("min", 0.2))), float(d.get("max", 3.0)))
        except (TypeError, ValueError):
            return None
        return round(v, 3)
    try:
        return round(float(d), 3) if float(d) > 0 else None
    except (TypeError, ValueError):
        return None


def _land_at(land, span, default, params=None):
    """A cue that follows the template's own duration-relative landing
    (``land``: clamp(span * frac + add, min, max)), e.g. counter's count
    landing min(1.0, max(0.5, 0.55 * duration)). ``param`` names a float
    param that, when positive, IS the landing (item seconds) — counter's
    ``land``, set on the spoken number's onset — capped like the template
    caps it: ``tail`` {frac, max, add} keeps it span - (min(span * frac,
    max) + add) clear of the end (counter: its exit plus 0.1 s)."""
    try:
        v = span * float(land.get("frac", 0.0)) + float(land.get("add", 0.0))
        if land.get("min") is not None:
            v = max(v, float(land["min"]))
        if land.get("max") is not None:
            v = min(v, float(land["max"]))
        p = _js_float((params or {}).get(land["param"])) if land.get("param") else None
        if p is not None and p > 0:
            tail = land.get("tail") if isinstance(land.get("tail"), dict) else {}
            cut = min(span * float(tail.get("frac", 0.0)), float(tail.get("max", span))) \
                + float(tail.get("add", 0.0))
            v = min(p, max(0.0, span - cut))
    except (TypeError, ValueError, AttributeError):
        return default
    return v


def _sfx_cues(spec, params, start, end, seed="", with_dur=False):
    """[(time, sound_id, gain_db)] for a template's declared sound roles,
    mapped onto approved library recordings (roles without one are skipped).
    A cue's time is the visual landing the sound HITS on (_apply_owned_sfx
    starts the recording early by its peak); ``land`` makes it follow a
    duration-relative landing instead of the fixed ``at``.
    A cue with ``when`` only sounds for matching params. A cue with
    ``repeat`` sounds once per entry of a list param: ``from`` +
    i*``every``; optional ``fit``/``min_every`` tighten ``every`` to
    (duration - fit)/(n - 1), ``require`` skips rows whose named field is
    blank, and ``field``/``offset`` use a row's own time. ``dur`` caps how
    long the sound plays (returned as a 4th element when with_dur)."""
    cues = []
    for n, c in enumerate(spec.get("sfx") or []):
        if not _cue_applies(c, params):
            continue
        row = sound_library.pick(c.get("kind") or "", seed=f"{seed}:{n}")
        if not row:
            continue
        gain = float(c.get("gain_db", row["gain_db"]))
        dur = _cue_dur(c, params)
        at = float(c.get("at") or 0.0)
        if isinstance(c.get("land"), dict):
            at = _land_at(c["land"], end - start, at, params)
        t = (end + at) if at < 0 else (start + at)
        rep = c.get("repeat")
        if rep and isinstance(params.get(rep.get("param")), list):
            entries = params[rep["param"]]
            if rep.get("require"):
                # rows the template drops (blank text) get no sound and no slot
                entries = [e for e in entries
                           if not isinstance(e, dict) or str(e.get(rep["require"]) or "").strip()]
            every = float(rep.get("every", 0.3))
            if rep.get("fit") is not None and len(entries) > 1:
                # the template tightens its cadence so every row lands before the exit
                every = min(every, max(float(rep.get("min_every", 0.22)),
                                       ((end - start) - float(rep["fit"])) / (len(entries) - 1)))
            for i, entry in enumerate(entries):
                off = float(rep.get("from", at)) + i * every
                # rows may carry their own landing time (e.g. checklist 'at')
                if rep.get("field") and isinstance(entry, dict):
                    v = _js_float(entry.get(rep["field"]))
                    if v is not None:
                        v = min(max(v, 0.0), max(0.0, (end - start) - 0.5))   # same clamp as the template
                        off = v + float(rep.get("offset", 0.0))
                cues.append((round(start + off, 3), row["id"], gain, dur))
            continue
        cues.append((round(t, 3), row["id"], gain, dur))
    cues = [c for c in cues if start - 0.01 <= c[0] <= end]
    return cues if with_dur else [c[:3] for c in cues]


def _owned_sfx_prefix(mid):
    return f"mg_{mid}_sfx"


def _apply_owned_sfx(ctx, edl, mid, cues):
    """Write a graphic's owned cues (ids mg_<mid>_sfxN), each placed so its
    recording HITS on the cue's landing and levelled against the voice there
    (sfx_mix.cue_gain: the role's level under the measured voice, the
    template's own declared gain kept as a bounded offset). Returns notes."""
    items = [s for s in (edl.get("sfx") or []) if not str(s.get("id", "")).startswith(_owned_sfx_prefix(mid))]
    prog = _program_duration(edl)
    notes, levels, heard = [], [], None
    live = [c for c in cues if c[0] <= prog - 0.05]
    try:
        voices = sfx_mix.voices_for(ctx, edl, [max(0.0, c[0]) for c in live])
    except Exception as e:  # noqa: BLE001
        print(f"[motion] cue levelling skipped: {str(e)[:160]}", flush=True)
        voices = {}
    for k, cue in enumerate(cues):
        t, kind, gain = cue[:3]
        dur = cue[3] if len(cue) > 3 else None
        if t > prog - 0.05:
            continue
        try:
            key = ensure_library_asset(ctx, kind)
        except Exception as e:  # noqa: BLE001
            notes.append(f"sound {kind} unavailable ({str(e)[:80]})")
            continue
        voice = sfx_mix.voice_at(voices, max(0.0, t))
        g = sfx_mix.cue_gain(kind, voice, gain)
        if g is None:
            g = gain
        else:
            levels.append(f"{kind}@{t:.2f}s {g:+g} dB")
            heard = heard or voice
        # t is the landing the sound HITS on: start early by its peak.
        pl = sound_library.place(kind, max(0.0, t), dur_s=dur)
        items.append({"id": f"{_owned_sfx_prefix(mid)}{k + 1}", "storage_key": key,
                      "at": pl["at"], "gain_db": g,
                      "purpose": f"{kind} for motion graphic {mid}"})
        for f in ("offset_s", "dur_s"):
            if pl[f]:
                items[-1][f] = pl[f]
    edl["sfx"] = items
    if levels:
        notes.append("sound cues levelled against the voice at their hits: "
                     + ", ".join(levels) + f" ({sfx_mix.voice_note(heard)})")
    return notes


def _probe_times(item):
    """Item-local seconds the write-time probe samples (the renderer's
    footprint fill samples the same ones)."""
    return motion_layer.probe_times(float(item["end"]) - float(item["start"]))


def _probe_item(item, W, H, fps=30.0):
    """Errors/visibility for an item at quarter scale, or None if the browser
    is unavailable here (the render path will still try)."""
    try:
        job = motion_templates.build_job(item, W, H, fps)
    except Exception as e:  # noqa: BLE001
        return {"errors": [str(e)[:200]], "visible_frames": 0, "samples": 0, "bboxes": []}
    try:
        return motion_engine.probe([job], [_probe_times(item)])[0]
    except motion_engine.MotionRenderError:
        return None


_PROBE_ONE = _probe_item


def _probe_items(items, W, H, fps=30.0):
    """_probe_item for several items in ONE browser session (the keep-out's
    alternatives). A replaced _probe_item (tests) is honoured item by item."""
    if _probe_item is not _PROBE_ONE:
        return [_probe_item(it, W, H, fps) for it in items]
    jobs, times, out = [], [], [None] * len(items)
    for k, it in enumerate(items):
        try:
            jobs.append((k, motion_templates.build_job(it, W, H, fps)))
            times.append(_probe_times(it))
        except Exception as e:  # noqa: BLE001
            out[k] = {"errors": [str(e)[:200]], "visible_frames": 0, "samples": 0, "bboxes": []}
    if jobs:
        try:
            reps = motion_engine.probe([j for _k, j in jobs], times)
        except motion_engine.MotionRenderError:
            reps = [None] * len(jobs)
        for (k, _j), rep in zip(jobs, reps):
            out[k] = rep
    return out


def _where(box):
    return f"\nDraws within x {box[0]:.2f}-{box[2]:.2f}, y {box[1]:.2f}-{box[3]:.2f} of the frame."


def _probe_full(ctx, edl, item):
    """(error, where-note, drawn bbox (x0, y0, x1, y1) fractions or None,
    the probe report or None)."""
    W, H = _canvas_size(ctx, edl)
    rep = _probe_item(item, W, H)
    if rep is None:
        return None, "\nNOTE: the composition could not be pre-checked here; render a preview to inspect it.", None, None
    if rep["errors"]:
        return (f"REJECTED: the composition raised a script error: {rep['errors'][0]}. "
                "Fix the HTML/params and try again."), "", None, rep
    if rep["visible_frames"] == 0:
        return ("REJECTED: the composition drew nothing visible at any sampled moment "
                "(check text/params, colors with zero alpha, or elements positioned off-frame)."), "", None, rep
    bb = rep["bboxes"]
    if bb:
        box = (min(b[0] for b in bb), min(b[1] for b in bb),
               max(b[2] for b in bb), max(b[3] for b in bb))
        return None, _where(box), box, rep
    return None, "", None, rep


def _probe_report(ctx, edl, item):
    """(error, where-note, drawn bbox (x0, y0, x1, y1) fractions or None)."""
    err, where, bbox, _rep = _probe_full(ctx, edl, item)
    return err, where, bbox


def _validate_and_probe(ctx, edl, item):
    err, where, _bbox = _probe_report(ctx, edl, item)
    return err, where


# ── behind the subject ────────────────────────────────────────────────────

def _matte_box(item, bbox):
    """(x, y, w, h) fractions the subject-coverage numbers are measured on:
    what the probe saw the composition draw, else the item's capture hint."""
    r = bbox or item.get("box")
    if not r:
        return None
    x0, y0, x1, y1 = [min(max(float(v), 0.0), 1.0) for v in r]
    if x1 - x0 < 0.01 or y1 - y0 < 0.01:
        return None
    return (x0, y0, x1 - x0, y1 - y0)


def _overlaps(items, s, e):
    return [it for it in items or []
            if float(it.get("start") or 0) < e and float(it.get("end") or 0) > s]


def _behind_report(stats, edl, item):
    """What the measurement found, in the add_text_behind voice."""
    bits = []
    if stats.get("cached"):
        bits.append("The subject mask for that exact moment was already "
                    "measured, so this cost nothing to add.")
    else:
        cov = float(stats.get("coverage") or 0.0)
        how = ("matted frame by frame by the person-matting model"
               if stats.get("engine") == "rvm" else
               "found frame by frame by the person-segmentation model"
               if stats.get("method") == "person" else
               "from a background photographed out of the shot itself")
        bits.append(
            f"MEASURED on the footage: the subject covers {cov * 100:.1f}% of "
            f"the frame on average across the window (peaking at "
            f"{float(stats.get('coverage_max') or 0) * 100:.1f}%), {how}. The "
            "graphic is drawn INTO the shot and the subject is laid back over "
            "it, so they pass in FRONT of it.")
        if stats.get("fell_back"):
            bits.append(
                "NOTE: the person model was unreachable, so this mask came "
                "from the photometric fallback — it needs a still camera and "
                "can miss a dark subject on a dark background. If the render "
                "shows the graphic over the subject, set_motion_graphic it "
                "again once the model is back.")
    tc, tw = stats.get("text_covered"), stats.get("text_width_covered")
    vis = stats.get("text_visible_mean")
    if vis is not None and vis < _at().BEHIND_VISIBLE_WARN \
            and not (tc is not None and tc < 0.02):
        bits.append(
            f"LEGIBILITY: on average {vis * 100:.0f}% of the graphic stays "
            "visible across the window (below the 65% a word needs to read "
            "at a glance).")
    if tc is not None and tc < 0.02:
        bits.append(
            f"WARNING: the subject crosses only {tc * 100:.1f}% of where the "
            "graphic draws, so on screen it will read as an ordinary overlay. "
            "Tell the user, and move it (params/box) to where the subject "
            "actually is, or shift the window to when they cross it.")
    elif tw is not None and tw >= 0.45:
        # "Right for a giant hero word" shipped broken words: a hero
        # ANYWHERE at 73% rendered 'ANYW.RE' over a tight single and
        # FRAGILE read 'FR GILE' (JRE #2054 part 2, 3856 job 89180, 3850).
        bits.append(
            f"LEGIBILITY: at its peak the subject covers {tw * 100:.0f}% of "
            "the graphic's WIDTH, so a word loses whole letters there "
            "('ANYWHERE' read 'ANYW.RE', 'FRAGILE' read 'FR GILE'). Right "
            "only if the subject SWEEPS PAST and the word re-emerges; when "
            "they hold still in front of it, raise it (params y) so the head "
            "crosses only the bottom of the letters, set the word beside the "
            "head, or make the type BIGGER (never smaller) — then look_at "
            "the rendered frame at the peak and say which you did.")
    elif tw is not None:
        bits.append(
            f"The subject crosses {tw * 100:.0f}% of the graphic's width at "
            f"most ({(tc or 0) * 100:.0f}% of its area), so the depth reads "
            "and the graphic stays legible.")
    s, e = float(item["start"]), float(item["end"])
    fx = edl.get("effects") or {}
    cards = _overlaps(fx.get("picture_cards"), s, e)
    if any(c.get("source") or c.get("panels") for c in cards):
        bits.append(
            "A footage card framed from the SOURCE is active over this "
            "window: it re-composes the footage, so the subject mask no "
            "longer lines up and the graphic renders IN FRONT of the picture "
            "there. Move it outside the card's window to keep the depth.")
    elif cards:
        bits.append(
            "A footage card is active over this window: the graphic is part "
            "of the PICTURE now, so it is framed inside the card with the "
            "footage (anything drawn outside frame.picture is cropped away). "
            "Design it for the picture area.")
    if _overlaps(fx.get("zooms"), s, e):
        bits.append("A zoom overlaps this window: the graphic lives in the "
                    "scene, so it scales with the picture.")
    bits.append(
        "It is bound to that FOOTAGE and that FRAMING: a later cut moves it "
        "with the shot and removes it if the footage is cut away. If the "
        "mask stops matching the picture — a cut lands inside the window, a "
        "speed ramp is put over its footage, set_frame changes the crop — it "
        "renders as an ordinary above-captions graphic (the edit that causes "
        "it says so; set_motion_graphic re-measures). A mask that fails to "
        "load at render time degrades the same way but only the render log "
        "records it, so never claim the depth from the EDL alone. NEXT: "
        "render_preview and check that the subject's edge reads cleanly in "
        "front of it.")
    return "\n" + "\n".join(bits)


def _attach_subject_matte(ctx, edl, item, bbox):
    """Measure (or reuse) the subject mask for a behind_subject item and
    store it on item['behind']. Returns (report, error_reply)."""
    if not getattr(ctx, "has_main_video", True):
        return None, ("REJECTED: layer='behind_subject' puts the graphic "
                      "behind the SUBJECT of a shot, and there is no main "
                      "video to find a subject in. Use layer='above_captions'.")
    s, e = float(item["start"]), float(item["end"])
    if e - s < BEHIND_MIN_S:
        return None, (f"REJECTED: the window is under {BEHIND_MIN_S}s — too "
                      "short for anyone to pass in front of a graphic.")
    box = _matte_box(item, bbox)
    if box is None and item.get("template") != "html":
        # no browser here (the agent, MCP and shorts lanes): the template's
        # estimated box, so the crossing numbers are still measured
        try:
            est = keepout.nominal_ink(item["template"], motion_templates.spec(item["template"]),
                                      item.get("params") or {}, frame=_canvas_size(ctx, edl))
            box = _matte_box({}, est) if est else None
        except Exception:  # noqa: BLE001
            box = None
    try:
        behind, stats, err = _at()._measure_subject_matte(
            ctx, edl, s, e, box, words=_BEHIND_WORDS)
    except Exception as ex:  # noqa: BLE001 — storage or the executor failed
        print(f"[motion] subject matte failed: {str(ex)[:200]}", flush=True)
        return None, (f"REJECTED: the subject could not be measured here "
                      f"({str(ex)[:160]}). Nothing was changed. "
                      + _BEHIND_WORDS["refuse_alt"])
    if err:
        return None, err
    if _tier(item.get("params")) == "hero":
        # a giant word behind the speaker is only safe on a mask that holds
        # the person: the photometric fallback loses a still speaker's face
        # (it read 4% coverage on the Thiel lecture and the word crossed his
        # eyes), so the hero tier takes the person model's mask or none
        cov = float(stats.get("coverage") or behind.get("coverage") or 0.0)
        method = stats.get("method") or behind.get("method")
        if method == "plate" or stats.get("fell_back") or cov < HERO_MIN_COVERAGE:
            why = ("only the photometric mask could be built, which loses a still speaker"
                   if method == "plate" or stats.get("fell_back") else
                   f"the subject covers only {cov * 100:.1f}% of the frame")
            return None, f"REJECTED: no person mask a hero word can sit behind: {why}."
        # ...and only where the render can composite it there (a crop that
        # follows the speaker, a source-fed card): the renderer's own rules
        try:
            from timeline import Timeline
            tl = Timeline(edl["keep"], edl.get("inserts") or [], edl.get("speed") or [])
            off = motion_layer.behind_why(edl, tl, dict(item, behind=behind))
        except Exception as ex:  # noqa: BLE001
            off = f"its window could not be checked ({str(ex)[:120]})"
        if off:
            return None, f"REJECTED: the render could not set a hero word behind the speaker: {off}."
    item["behind"] = behind
    return _behind_report(stats, edl, item), None


# A hero word goes behind the speaker only on a person-model mask that
# covers at least this share of the frame on average over its window.
HERO_MIN_COVERAGE = 0.08


# ── face and safe-area keep-out (worker/keepout.py) ───────────────────────
# Measured exact frames per tool context: a write re-checked by a later
# set_motion_graphic (or a neighbour on the same footage) reuses them.
KEEPOUT_FRAME_CAP = 60


# The jump-cut note (taste.uncovered_jump_cuts) measures the two frames either
# side of a cut; it keeps its own cache so it never spends the keep-out's.
JUMPCUT_FRAME_CAP = 2 * 24


def _face_measure(ctx, cache_attr="_keepout_faces", cap=KEEPOUT_FRAME_CAP):
    """src_t -> face boxes on that exact source frame (keepout.detect_faces),
    or None when this context cannot decode the footage (the index's
    spatial samples answer instead). Results are cached on the context under
    ``cache_attr``, at most ``cap`` frames."""
    if not getattr(ctx, "has_main_video", True):
        return None
    try:
        proxy = ctx.proxy_path()
        workdir = ctx.workdir
    except Exception:  # noqa: BLE001 — no proxy here: index evidence only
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
        fp = os.path.join(workdir, f"keepout_{int(round(key * 100))}.jpg")
        try:
            media.frame_at(proxy, key, fp, width=480)
            faces = keepout.detect_faces(fp)
        except Exception:  # noqa: BLE001 — that moment falls back to the index
            faces = None
        if not faces:
            # q1228: a drawn face or a game menu the detectors cannot see, boxed by subject_look's vision look
            import subject_look
            seen = subject_look.boxes_near(getattr(ctx, "index", None), key)
            if seen:
                faces = seen
        cache[key] = faces
        return faces
    return measure


def jump_cut_measure(ctx):
    """The face measure taste.critique uses for its jump-cut note (two frames
    per cut, its own cache), or None when the context has no main video.

    LAZY: render_preview hands this to every critique, and most renders have
    no bare jump cut to measure, so the proxy is only resolved (leased or
    downloaded) on the first frame actually asked for. A context that cannot
    decode the footage then answers None per moment and the index's samples
    stand in, exactly as an eager None would have."""
    if not getattr(ctx, "has_main_video", True):
        return None
    state = {}

    def measure(src_t):
        if "fn" not in state:
            state["fn"] = _face_measure(ctx, "_jumpcut_faces",
                                        JUMPCUT_FRAME_CAP)
        return state["fn"](src_t) if state["fn"] else None
    return measure


def _mutes_captions(item):
    """Does the item hide every caption in its window? Never any more
    (round 6, every heard word reaches the screen once): whatever its
    mute_captions, the captions it does not show stay on screen beside it."""
    return False


def _caption_anchors(ctx, edl, item):
    """Usual anchor ys of the transcript captions on screen during the item
    ([] when there are none). The solver prices a spot on their band; the
    captions keep running beside the graphic whatever its mute_captions."""
    caps = edl.get("captions")
    index = getattr(ctx, "index", None) or {}
    if not (isinstance(caps, dict) and caps.get("mode") == "from_transcript") \
            or _mutes_captions(item) or not index.get("words") or not edl.get("keep"):
        return []
    try:
        import captions as caplib
        from timeline import Timeline
        tl = Timeline(edl["keep"], edl.get("inserts") or [], edl.get("speed"))
        others = dict(edl, motion=[m for m in edl.get("motion") or []
                                   if m.get("id") != item.get("id")])
        words = caplib.transcript_words(others, index, tl,
                                        caplib.effective_caption_mutes(others))
        s, e = float(item["start"]), float(item["end"])
        ys = set()
        for w in words:
            if float(w["t1"]) <= s or float(w["t0"]) >= e:
                continue
            src = (float(w.get("src_t0", 0)) + float(w.get("src_t1", 0))) / 2.0
            y, _band = caption_carry.normal_place(edl, src)
            ys.add(round(float(y), 3))
        return sorted(ys)
    except Exception as ex:  # noqa: BLE001 — a lint never blocks the edit
        print(f"[motion] keep-out caption read skipped: {str(ex)[:160]}", flush=True)
        return []


def _fmt(v):
    return f"{v:g}" if isinstance(v, (int, float)) and not isinstance(v, bool) else str(v)


def _implicit(key, sp):
    """What an absent knob means: its default, else the centre for x and
    the maximum for a size/width (word_slam's unset width is its 0.85)."""
    if "default" in sp:
        return sp["default"]
    return 0.5 if key == "x" else sp.get("max") if key in ("width", "size", "scale") else None


def _scene_boxes(ctx, edl, item):
    """Scene text (caption_place.scene_boxes: a shirt print, a sign, a
    laptop's stickers) on the canvas over the item's window, as a soft
    keep-out for the solver; [] when unknown."""
    index = getattr(ctx, "index", None) or {}
    if not getattr(ctx, "has_main_video", True) or not edl.get("keep"):
        return []
    try:
        from timeline import Timeline
        W, H = _canvas_size(ctx, edl)
        tl = Timeline(edl["keep"], edl.get("inserts") or [], edl.get("speed") or [])
        return caption_place.scene_boxes(edl, index, tl, W, H, float(item["start"]),
                                         float(item["end"]))
    except Exception as ex:  # noqa: BLE001 — evidence, never a blocker
        print(f"[motion] scene text skipped: {str(ex)[:160]}", flush=True)
        return []


def _automatic_source_words(ctx, edl, item, W, H):
    """Printed source words across an automatic graphic's camera movement."""
    if not getattr(ctx, "first_cut_auto_graphic", False) or not edl.get("keep"):
        return []
    import math
    from timeline import Timeline
    from talk_craft import _on_card
    tl = Timeline(edl["keep"], edl.get("inserts") or [], edl.get("speed") or [])
    a, b = float(item["start"]), min(float(item["end"]), tl.out_duration)
    steps = min(keepout.MAX_TRACK, max(2, math.ceil(max(0, b-a) / .1) + 1))
    boxes = set()
    for i in range(steps):
        t = a + max(0, b-a-.001) * i / (steps-1)
        if _on_card(edl, t, t):
            continue  # an opaque full-frame card actually hides the upload
        boxes.update(tuple(z) for z in caption_place.text_boxes(
            edl, getattr(ctx, "index", None) or {}, tl, W, H, t, t))
    return sorted(boxes)


def _relocate(item, spec, box, zones, track, W, H, bands, off_face=True, scene=(),
              mark=None, pin=None, obstacles=()):
    """Search and verify a clear placement: (patch, real ink box, params,
    the verifying probe report) or None. Alternatives the solver cannot
    predict (another align/side) are probed first, then the cheapest
    distinct candidates are rendered in one browser session and the first
    whose REAL ink is off the faces and inside the safe area wins. A second
    round searches y over what the first one measured, plus a measured
    ladder of size steps; a last round tries the cheapest spots priced
    without caption room when nothing that leaves the captions a band
    verified. ``bands`` = (caption blocks, caption obstacles):
    ink on a block pays CAPTION_PENALTY; only touching an obstacle
    (keepout.caption_obstacle: where the caption plan sees the stored box
    collide) pays CAPTION_NEAR_PENALTY, and either pays
    CAPTION_NO_ROOM_PENALTY on top where the plan could not move the
    captions clear beside it (keepout.caption_room, the optional third
    member)."""
    times = _probe_times(item)
    pspec = spec.get("params") or {}
    alts = []
    for key in keepout.HORIZONTAL_KEYS:
        p = pspec.get(key) or {}
        if p.get("type") != "enum" or item.get("box"):
            continue
        cur = (item.get("params") or {}).get(key, p.get("default"))
        alts += [{key: v} for v in p.get("values") or []
                 if v != cur and v in ("left", "center", "right")]
    variants = []
    if alts:
        reps = _probe_items([dict(item, params=dict(item["params"], **a)) for a in alts], W, H)
        for a, rep in zip(alts, reps):
            if rep and not rep.get("errors") and rep.get("visible_frames"):
                variants.append((a, keepout.settled_ink(rep, times)))
    mouths = keepout.zones_of(track, keepout.mouth_zone)
    chins = keepout.zones_of(track, keepout.chin_zone)
    known = []                       # measured (patch without y, box at the current y)
    ycur = keepout.num(item.get("params") or {}, "y", (pspec.get("y") or {}).get("default", 0.5))
    room = bands[2] if len(bands) > 2 else None
    fallback = []
    for rnd in range(3):
        if rnd == 1 and not pin:
            # Even when no predicted placement fits, measure smaller
            # layouts. Otherwise an empty first round skips the ladder
            # entirely, leaving automatic type on a face without trying
            # the template's actual reflow at smaller sizes.
            known += _size_ladder(item, spec, W, H, times)
        if rnd == 2:
            # Spots that leave the captions a band were searched first; when
            # none of them verified, the cheapest spots priced without that
            # (a plain shift out of the rail) still get their turn, so a
            # verify budget spent on spots whose real ink grazes the face
            # never leaves the graphic where it collided.
            picks = fallback
        else:
            kw = dict(captions=bands[0], near_captions=bands[1], predict=rnd == 0,
                      mouths=mouths, scene=scene, chins=chins, mark=mark,
                      pin_size=bool(pin), obstacles=obstacles,
                      clear_penalty=keepout.CLEAR_PENALTY if off_face else 0.0)
            args = (item["template"], spec, item.get("params") or {},
                    box if rnd == 0 else None, variants if rnd == 0 else known,
                    zones, W, H)
            picks = keepout.distinct(keepout.candidates(*args, room=room, **kw), 6)
            if rnd == 0 and room is not None:
                seen = {json.dumps(p, sort_keys=True) for _c, p, _b in picks}
                fallback = [c for c in keepout.distinct(keepout.candidates(*args, **kw), 3)
                            if json.dumps(c[1], sort_keys=True) not in seen]
        if not picks:
            if rnd == 2:
                return None
            continue
        trials = []
        for _cost, patch, _pred in picks:
            try:
                params = motion_templates.check_params(item["template"],
                                                       dict(item["params"], **patch),
                                                       html=item.get("html"))
            except ValueError:
                params = None
            trials.append(dict(item, params=params) if params is not None else None)
        reps = iter(_probe_items([t for t in trials if t is not None], W, H))
        for (_cost, patch, _pred), trial in zip(picks, trials):
            rep = next(reps) if trial is not None else None
            if not rep or rep.get("errors") or not rep.get("visible_frames"):
                continue
            real = keepout.settled_ink(rep, times)
            if not real:
                continue
            if not keepout.safe_issues(real, W, H) and not keepout.assess(real, track)["hit"] \
                    and not keepout.on_mark(real, mark) \
                    and not any(keepout.inter(real, z) > 1e-6 for z in obstacles):
                return patch, real, trial["params"], rep
            # the real box of that knob setting, for a y-only second round
            dy = float(patch.get("y", ycur)) - ycur if "y" in patch else 0.0
            known.append(({k: v for k, v in patch.items() if k != "y"},
                          keepout.shift(real, 0.0, -dy)))
    return None


def _size_ladder(item, spec, W, H, times):
    """Measured boxes for a ladder of smaller size/width values at the
    current y: a template that fits its type to the safe width keeps the
    same width over the first size steps (hook_title, marker_text), so the
    solver's scaled prediction cannot see where it starts to narrow."""
    pspec = spec.get("params") or {}
    sizer = next((k for k in ("width", "size", "scale")
                  if (pspec.get(k) or {}).get("type") == "float"), None)
    if not sizer:
        return []
    sp = pspec[sizer]
    cur = keepout.num(item.get("params") or {}, sizer, sp.get("default", sp.get("max", 1.0)))
    lo = float(sp.get("min", 0.0))
    vals = sorted({round(max(lo, cur * f), 3) for f in (0.95, 0.9, 0.85, 0.8, 0.75, 0.7, 0.65, 0.6)}
                  - {round(cur, 3)},
                  reverse=True)
    if not vals:
        return []
    reps = _probe_items([dict(item, params=dict(item["params"], **{sizer: v})) for v in vals], W, H)
    out = []
    for v, rep in zip(vals, reps):
        if rep and not rep.get("errors") and rep.get("visible_frames"):
            real = keepout.settled_ink(rep, times)
            if real:
                out.append(({sizer: v}, real))
    return out


def _set_footprint(item, box, zones, W, H, estimated=False, edl=None):
    """Store the item's ONE measurement (MotionItem.footprint): the box the
    captions keep clear of at its final placement, the frame aspect it was
    measured at and the face zones of its window, stamped with the picture
    geometry they were measured on (caption_carry.face_geometry: a later
    zoom, re-cut or reframe makes them stale; caption_carry reads it).
    No box drops it: the renderer measures before it builds captions."""
    if box:
        item["footprint"] = caption_carry.make_footprint(
            keepout.rounded(box, 4), W, H, [keepout.rounded(z, 4) for z in zones],
            estimated=estimated,
            geo=caption_carry.face_geometry(edl) if edl is not None else None)
    else:
        item.pop("footprint", None)


def _keep_out(ctx, edl, item, rep):
    """Compare the probed graphic with the speaker's face and the safe area,
    move it to the nearest clear zone when it collides, and record its
    footprint. Mutates ``item``; returns (report text, new where-note or
    None). Never blocks the write: anything that cannot be measured leaves
    the item as placed (and unmeasured: the renderer measures it)."""
    item.pop("footprint", None)
    if rep is not None and rep.get("errors"):
        return "", None
    placed = {k: json.loads(json.dumps(item[k])) for k in ("params", "box") if k in item}
    try:
        if rep is None:
            return _keep_out_estimated(ctx, edl, item)
        return _keep_out_inner(ctx, edl, item, rep)
    except Exception as ex:  # noqa: BLE001 — a measurement never blocks an edit
        print(f"[motion] keep-out skipped: {str(ex)[:200]}", flush=True)
        item.pop("footprint", None)
        item.update(placed)       # a half-finished move is not reported, so undo it
        return "", None


def keep_out_under_camera(ctx, edl, start, end):
    """Re-check the graphics on screen over program [start, end] after a
    camera move (a zoom, a zoom path) was written there: each is compared
    with the face AS FRAMED UNDER THE MOVE (keepout.face_track maps the face
    through the zooms), and one the move now pushes the face into is placed
    again by the same keep-out its own write runs (probed where a browser
    is, estimated where not). Judged (round 5): Thiel's 'it's not quite
    been' kicker sat on his chin under a +12% step. Mutates edl['motion'];
    returns the notes for the tool's reply ([] when nothing collides).
    Never blocks the camera move."""
    out = []
    try:
        s0, e0 = float(start), float(end)
        items = [dict(m) for m in edl.get("motion") or []]
        index = getattr(ctx, "index", None) or {}
        if not items or not getattr(ctx, "has_main_video", True) or not edl.get("keep"):
            return out
        W, H = _canvas_size(ctx, edl)
        changed = False
        for k, m in enumerate(items):
            try:
                a, b = max(s0, float(m["start"])), min(e0, float(m["end"]))
            except (KeyError, TypeError, ValueError):
                continue
            if b - a < 0.1 or m.get("allow_face_overlap") or m.get("layer") == "behind_subject":
                continue
            spec = motion_templates.spec(m["template"])
            box = (m.get("footprint") or {}).get("box")
            if not box or not keepout.applicable(m["template"], spec, m.get("layer")):
                continue
            track = keepout.face_track(edl, index, W, H, a, b, measure=_face_measure(ctx))
            if not keepout.assess(tuple(box), track)["hit"]:
                continue
            err, _where_note, _bbox, rep = _probe_full(ctx, edl, m)
            if err:
                continue
            note, _moved = _keep_out(ctx, edl, m, rep)
            items[k] = m
            changed = True
            out.append(f"KEEP-OUT under the camera move: graphic '{m.get('id')}' "
                       f"({m['template']}) met the face as framed at {a:.2f}-{b:.2f}s."
                       + (note or " It stays as placed: check it in the preview."))
        if changed:
            edl["motion"] = items
    except Exception as ex:  # noqa: BLE001 — a check never blocks the edit
        print(f"[motion] camera keep-out skipped: {str(ex)[:200]}", flush=True)
    return out


def _attach_reading(ctx, edl, item):
    """Time a word-timed item (spec ``reads_onsets``/``reads_phrase``: a
    lockup, marker_text) to the speech it shows before it is probed and
    stored: its printed words land on their spoken onsets
    (caption_carry.readings; a lockup's phrase's other words stay captioned
    beside it). The renderer recomputes it for the program as it is then."""
    if not caption_carry.reads_onsets(item):
        item.pop("reading", None)
        return
    index = getattr(ctx, "index", None) or {}
    rd = None
    if index.get("words") and edl.get("keep"):
        try:
            from timeline import Timeline
            tl = Timeline(edl["keep"], edl.get("inserts") or [], edl.get("speed"))
            probe = dict(edl, motion=[m for m in edl.get("motion") or []
                                      if m.get("id") != item.get("id")] + [item])
            rd = caption_carry.readings(probe, index, tl).get(item.get("id"))
        except Exception as e:  # noqa: BLE001 — the lockup reveals on its 'at' times
            print(f"[motion] lockup reading skipped: {str(e)[:160]}", flush=True)
    if rd:
        item["reading"] = rd
    else:
        item.pop("reading", None)


# A stored bridge line grew a lockup's estimated box (caption_carry.
# bridged_box); a lockup sets none since round 4 (LOCKUP_SETS_BRIDGES), so
# this is the box itself for every reading written now.
BRIDGE_LINE_H = caption_carry.BRIDGE_LINE_H
BRIDGE_LINE_CHARS = caption_carry.BRIDGE_LINE_CHARS
_bridged = caption_carry.bridged_box


def _pinned_size(spec, item, ctx=None):
    """The size knob (width/size/scale) the keep-out may NOT step down: one
    the editor set (a value other than the template's default). Oct 11 run:
    set_motion_graphic(width=0.544) came back at 0.435 — and an end-time-only
    write did the same — because the ESTIMATED box (18% taller than the
    render) grazed the mouth; the hook rendered at 6.6% of the frame, under
    the 7% floor, and the short was killed. An explicit size moves (y, x,
    align) or stays where it is with a NOTE; it is never shrunk silently.
    None when the size is the template default or the first-film chain
    selected it automatically. Explicit editor dimensions remain pinned."""
    if (getattr(ctx, "first_cut_auto_graphic", False) or
            (getattr(ctx, "first_cut_auto_title_size", False)
             and item.get("template") == "hook_title")):
        return None
    pspec = (spec or {}).get("params") or {}
    sizer = next((k for k in ("width", "size", "scale")
                  if (pspec.get(k) or {}).get("type") == "float"), None)
    if not sizer:
        return None
    sp = pspec[sizer]
    default = sp.get("default", sp.get("max"))
    val = (item.get("params") or {}).get(sizer)
    if val is None or default is None:
        return None
    try:
        return sizer if abs(float(val) - float(default)) > 1e-6 else None
    except (TypeError, ValueError):
        return None


def _mark_of(item, W, H, ctx=None, edl=None):
    """The corner mark's reserved box a graphic keeps off (keepout.on_mark),
    or None: a persistent band headline (band_type lays it out around the
    mark), a portrait frame's absence, or a graphic over a picture card's
    or letterbox's band (the band machinery judges those: _band_spill_note
    names a lockup rising into the mark's zone, and the render measures
    it; moving it here pushed band lockups down onto the card)."""
    if motion_templates.persistent(item) or not keepout.portrait(W, H):
        return None
    if edl is not None:
        try:
            video = (getattr(ctx, "index", None) or {}).get("video") or {}
            src = ((video["width"], video["height"])
                   if video.get("width") and video.get("height")
                   and not edl.get("canvas") else None)
            if headline_band(edl, float(item["start"]), float(item["end"]),
                             W, H, src=src):
                return None
        except Exception:  # noqa: BLE001 — no band known: judge the mark
            pass
    return keepout.mark_zone(W, H)


def _band_mark(item, W, H, ctx=None, edl=None):
    """The corner mark's reserved box for a graphic _mark_of leaves to the
    band machinery (one set over a picture card's or letterbox's band), or
    None. The band note (_band_spill_note) only named a lockup rising into
    the mark past the estimate's 0.05 tolerance and never moved it, and the
    keep-out solver was given no mark there, so a face move could land a
    graphic ON the mark: Gates s04 (4385 v26) shipped 'fifteen' from y 0.100
    and 'payoff' from y 0.065 under the free-tier mark, the hook word_slam
    was moved up to y 0.205 into it. Persistent band headlines stay
    band_type's (laid out around the mark)."""
    if motion_templates.persistent(item) or not keepout.portrait(W, H) \
            or item.get("layer") == "behind_subject":
        return None
    if _mark_of(item, W, H, ctx, edl) is not None:
        return None
    return keepout.mark_zone(W, H)


def _band_of(ctx, edl, item, W, H):
    try:
        video = (getattr(ctx, "index", None) or {}).get("video") or {}
        src = ((video["width"], video["height"])
               if video.get("width") and video.get("height")
               and not edl.get("canvas") else None)
        return headline_band(edl, float(item["start"]), float(item["end"]),
                             W, H, src=src)
    except Exception:  # noqa: BLE001
        return None


# An ESTIMATED box (no browser on the production lanes) runs a little taller
# than the render: a band graphic is moved off the mark only when its
# estimate reaches this far into the mark's box (Gates s04: 'fifteen' was
# estimated 0.047 into it and rendered 0.027 into it; 'payoff' 0.06 / 0.062).
MARK_EST_TOL = 0.02
# A band-layout graphic on the mark may shrink this far to fit the band
# beside/under the mark (the face keep-out's own steps stop at 75%).
BAND_MARK_SHRINK = (0.9, 0.8, 0.7, 0.6)


def _band_mark_fix(ctx, edl, item, spec, box, zone, W, H, pin, kw):
    """(patch, box) that takes a band-layout graphic off the corner mark
    while it stays in the free band above the card (y from the mark's floor
    to the picture's top, within the estimate's tolerance) and off every
    face, or None. Tries its own y/x first, then size steps the editor did
    not pin (down to 60%)."""
    band = _band_of(ctx, edl, item, W, H)
    if not band or not box:
        return None
    top, bottom, _what = band
    pic = bottom + HEADLINE_GAP
    tol = BAND_SPILL_EST_TOL
    template = item["template"]
    params0 = dict(item.get("params") or {})
    pspec = (spec or {}).get("params") or {}
    sizer = next((k for k in ("width", "size", "scale")
                  if (pspec.get(k) or {}).get("type") == "float"), None)
    bases = [({}, params0, box, 0.0)]
    if sizer and not pin:
        sp = pspec[sizer]
        cur = float(params0.get(sizer, sp.get("default", sp.get("max", 1.0))))
        for f in BAND_MARK_SHRINK:
            val = round(cur * f, 3)
            if val < float(sp.get("min", 0.0)):
                continue
            pf = dict(params0, **{sizer: val})
            bf = keepout.nominal_ink(template, spec, pf, frame=(W, H))
            if bf:
                bases.append(({sizer: val}, pf, _bridged(bf, item) or bf,
                              keepout.SHRINK_COST * (1 - f)))
    best = None
    for patch0, pf, bf, c0 in bases:
        cands = keepout.candidates(template, spec, pf, bf, [], kw.get("zones") or [],
                                   W, H, mark=zone, pin_size=True,
                                   mouths=kw.get("mouths") or (),
                                   chins=kw.get("chins") or (),
                                   captions=kw.get("captions") or (),
                                   near_captions=kw.get("near_captions") or (),
                                   scene=kw.get("scene") or (),
                                   obstacles=kw.get("obstacles") or ())
        for cost, patch, nb in cands:
            if nb[1] < top - keepout.EDGE_TOL or nb[3] > pic + tol:
                continue
            total = cost + c0
            if best is None or total < best[0]:
                best = (total, dict(patch0, **patch), nb)
            break               # candidates are sorted: the first is its best
    return (best[1], best[2]) if best else None


def _mark_warning(item, box, zone, est):
    return (f"WARNING (corner mark): {'by its estimated size ' if est else ''}"
            f"'{item.get('id')}' draws from y {box[1]:.3f} into the free-tier corner "
            f"mark's box (top-right, x {zone[0]:.2f}-{zone[2]:.2f}, down to y "
            f"{zone[3]:.3f}), and no placement in the band above the picture clears it. "
            "A free-tier final burns the mark over it and the render's picture check "
            "names it: make it smaller or shorter, set it left of the mark, or move it "
            "onto the picture (off the face).")


def _what_hit(hit):
    return ("the speaker's mouth" if hit.get("mouth") else
            "the speaker's chin" if hit.get("chin") else "the speaker's face")


def _keep_out_estimated(ctx, edl, item):
    """The keep-out on a lane with no browser to probe the composition. The
    agent, MCP and shorts lanes ship no Chromium, so this is what production
    writes run. The face is measured as usual and compared with the
    template's NOMINAL ink (keepout.nominal_ink). A collision moves it by
    the same solver without a verifying render, to a spot a full CLEARANCE
    off the face: the estimate can be a wrapped line short (the Elon lower
    third's role ran to two lines, and a graze on the estimate still sat on
    his mouth). Templates whose width is their own knob
    (keepout.COLUMN_TEMPLATES) are kept out of the side margins and the
    button rail too. The estimated box is stored as the footprint (flagged
    ``estimated``), so the caption plan steps around the graphic here as
    well; the renderer measures the real box before it burns captions. The
    reply says the box was estimated."""
    template = item["template"]
    spec = motion_templates.spec(template)
    if not keepout.applicable(template, spec, item.get("layer")):
        return "", None
    W, H = _canvas_size(ctx, edl)
    box = _bridged(keepout.nominal_ink(template, spec, item.get("params") or {},
                                       frame=(W, H)), item)
    if not box:
        return "", None
    s, e = float(item["start"]), float(item["end"])
    track = []
    if getattr(ctx, "has_main_video", True):
        track = keepout.face_track(edl, getattr(ctx, "index", None) or {}, W, H, s, e,
                                   measure=_face_measure(ctx))
    zones = keepout.zones_of(track)
    allow = bool(item.get("allow_face_overlap"))
    hit = keepout.assess(box, track)
    face_bad = hit["hit"] and not allow
    source_words = _automatic_source_words(ctx, edl, item, W, H)
    source_bad = any(keepout.inter(box, z) > 1e-6 for z in source_words)
    issues = ([i for i in keepout.safe_issues(box, W, H) if i in ("side", "rail")]
              if template in keepout.COLUMN_TEMPLATES else [])
    mark = _mark_of(item, W, H, ctx, edl)
    bmark = None if mark is not None else _band_mark(item, W, H, ctx, edl)
    if keepout.on_mark(box, mark):
        issues.append("mark")
    pin = _pinned_size(spec, item, ctx)
    bands = _caption_anchors(ctx, edl, item)
    notes = []
    if face_bad or ((issues or source_bad) and not allow):
        why = []
        if source_bad:
            why.append("covered the upload's printed words")
        what = _what_hit(hit)
        if face_bad:
            w0, w1 = hit["when"]
            why.append(f"covered {what} at {w0:.2f}-{w1:.2f}s")
        why += [keepout.ISSUE_TEXT[i] for i in issues]
        kw = dict(captions=[keepout.caption_band(y) for y in bands],
                  near_captions=[keepout.caption_obstacle(y) for y in bands],
                  room=keepout.caption_room(bands, zones, W, H),
                  mouths=keepout.zones_of(track, keepout.mouth_zone),
                  chins=keepout.zones_of(track, keepout.chin_zone),
                  mark=mark if mark is not None else bmark, pin_size=bool(pin),
                  clear_penalty=keepout.CLEAR_PENALTY if face_bad else 0.0,
                  scene=_scene_boxes(ctx, edl, item), obstacles=source_words)
        params0 = item.get("params") or {}
        # another side/align the estimate can draw (the lower third's side)
        variants = []
        for key in keepout.HORIZONTAL_KEYS:
            p = (spec.get("params") or {}).get(key) or {}
            if p.get("type") != "enum" or item.get("box"):
                continue
            cur = params0.get(key, p.get("default"))
            for v in p.get("values") or []:
                alt = _bridged(keepout.nominal_ink(template, spec, dict(params0, **{key: v}),
                                                   frame=(W, H)), item)
                if v != cur and v in ("left", "center", "right") and alt \
                        and keepout.rounded(alt) != keepout.rounded(box):
                    variants.append(({key: v}, alt))
        cands = keepout.candidates(template, spec, params0, box, variants, zones, W, H,
                                   require_clear=face_bad, **kw)
        if face_bad and not cands:
            cands = keepout.candidates(template, spec, params0, box, variants, zones, W, H, **kw)
        if face_bad and track:
            # #2474: the solver predicts a moved box by scaling the first one; the template's own
            # clamp into its safe band can still land that spot on the chin. Each candidate is
            # estimated again at its own params, and the ones clear of the face go first.
            def _clear(c):
                try:
                    nb = _bridged(keepout.nominal_ink(template, spec, dict(params0, **c[1]),
                                                      frame=(W, H)), item)
                except Exception:  # noqa: BLE001 - its own prediction stands
                    nb = c[2]
                return 0 if nb and not keepout.assess(nb, track)["hit"] else 1
            cands = sorted(cands[:24], key=_clear)
        moved = False
        for _cost, patch, pred in cands[:3]:
            try:
                params = motion_templates.check_params(template, dict(item["params"], **patch),
                                                       html=item.get("html"))
            except ValueError:
                continue
            pspec = spec.get("params") or {}
            changes = ", ".join(f"{k} {_fmt(params0.get(k, _implicit(k, pspec.get(k) or {})))} → "
                                f"{_fmt(params.get(k))}" for k in sorted(patch))
            item["params"] = params
            box = _bridged(keepout.nominal_ink(template, spec, params, frame=(W, H)),
                           item) or pred
            place = keepout.where_label(box, zones) if face_bad else ""
            notes.append(
                f"KEEP-OUT (estimated): by the template's estimated size it {' and '.join(why)}, "
                "so it moved" + (f" {place}" if place else "") + f" ({changes}). This lane "
                "cannot render the graphic, so its box was estimated from the template: check "
                "the placement in the preview."
                + (" Pass allow_face_overlap=true only for a deliberate design over the face."
                   if face_bad else ""))
            moved = True
            break
        if not moved:
            kept = (f" Its {pin} {_fmt(params0.get(pin))} is yours, so the "
                    "keep-out did not shrink it." if pin else "")
            notes.append(
                f"NOTE (keep-out, estimated): by the template's estimated size it "
                f"{' and '.join(why)}, and no clear zone fits it." + kept
                + " Check the preview's measured frames"
                + (": move it (y), shorten the copy, put it on a moment where "
                   "the face is elsewhere, or pass allow_face_overlap=true if "
                   "deliberate." if face_bad else ": make it smaller or move it."))
    elif allow and issues:
        notes.append("NOTE (keep-out, estimated): kept as designed (allow_face_overlap), but by "
                     "the template's estimated size it "
                     + " and ".join(keepout.ISSUE_TEXT[i] for i in issues) + ".")
    if bmark is not None and not allow and keepout.on_mark(
            box, (bmark[0], bmark[1], bmark[2], bmark[3] - MARK_EST_TOL)):
        kw_b = dict(zones=zones, mouths=keepout.zones_of(track, keepout.mouth_zone),
                    chins=keepout.zones_of(track, keepout.chin_zone),
                    captions=[keepout.caption_band(y) for y in bands],
                    near_captions=[keepout.caption_obstacle(y) for y in bands],
                    scene=_scene_boxes(ctx, edl, item), obstacles=source_words)
        fix = _band_mark_fix(ctx, edl, item, spec, box, bmark, W, H, pin, kw_b)
        params = None
        if fix:
            try:
                params = motion_templates.check_params(
                    template, dict(item["params"], **fix[0]), html=item.get("html"))
            except ValueError:
                params = None
        if params is not None:
            old_p = item.get("params") or {}
            pspec = spec.get("params") or {}
            changes = ", ".join(
                f"{k} {_fmt(old_p.get(k, _implicit(k, pspec.get(k) or {})))} → "
                f"{_fmt(params.get(k))}" for k in sorted(fix[0]))
            item["params"] = params
            box = _bridged(keepout.nominal_ink(template, spec, params, frame=(W, H)),
                           item) or fix[1]
            notes.append(
                f"KEEP-OUT (corner mark, estimated): by the template's estimated size it "
                f"{keepout.ISSUE_TEXT['mark']}, so it moved inside the band above the "
                f"picture ({changes}). Check the placement in the preview.")
        else:
            notes.append(_mark_warning(item, box, bmark, True))
    _set_footprint(item, box, zones, W, H, estimated=True, edl=edl)
    return "".join("\n" + n for n in notes), None


def _keep_out_inner(ctx, edl, item, rep):
    """The keep-out on a probed graphic: its INK box (motion_engine.INK_ALPHA,
    what hides a face) against the face and the safe area; the stored
    footprint is the COVER box (COVER_ALPHA, what a caption must clear) of
    the final placement's probe."""
    W, H = _canvas_size(ctx, edl)
    times = _probe_times(item)
    box = keepout.settled_ink(rep, times)
    if not box:
        # nothing opaque enough to hide a face (a light leak, a soft
        # glow): no keep-out, and the captions clear whatever it covers
        _set_footprint(item, keepout.cover_box(rep, times), [], W, H)
        return "", None
    template = item["template"]
    spec = motion_templates.spec(template)
    s, e = float(item["start"]), float(item["end"])
    track = []
    if getattr(ctx, "has_main_video", True):
        track = keepout.face_track(edl, getattr(ctx, "index", None) or {}, W, H, s, e,
                                   measure=_face_measure(ctx))
    zones = keepout.zones_of(track)
    allow = bool(item.get("allow_face_overlap"))
    hit = keepout.assess(box, track)
    issues = keepout.safe_issues(box, W, H)
    mark = _mark_of(item, W, H, ctx, edl)
    bmark = None if mark is not None else _band_mark(item, W, H, ctx, edl)
    if keepout.on_mark(box, mark):
        issues.append("mark")
    pin = _pinned_size(spec, item, ctx)
    movable = keepout.applicable(template, spec, item.get("layer"))
    bands = _caption_anchors(ctx, edl, item)
    notes = []
    face_bad = hit["hit"] and not allow and item.get("layer") != "behind_subject"
    source_words = _automatic_source_words(ctx, edl, item, W, H)
    source_bad = any(keepout.inter(box, z) > 1e-6 for z in source_words)
    if movable and not allow and (face_bad or issues or source_bad):
        why = []
        if source_bad:
            why.append("covered the upload's printed words")
        if face_bad:
            what = _what_hit(hit)
            w0, w1 = hit["when"]
            why.append(f"covered {what} at {w0:.2f}-{w1:.2f}s")
        why += [keepout.ISSUE_TEXT[i] for i in issues]
        # priced exactly as the caption plan will see it: the stored COVER
        # box reaches past the ink (a scrim's core) by the same margins
        cover0 = keepout.cover_box(rep, times)
        grow = ((max(0.0, box[1] - cover0[1]), max(0.0, cover0[3] - box[3]))
                if cover0 else (0.0, 0.0))
        found = _relocate(item, spec, box, zones, track, W, H,
                          ([keepout.caption_band(y) for y in bands],
                           [keepout.caption_obstacle(y, grow) for y in bands],
                           keepout.caption_room(bands, zones, W, H, grow)),
                          off_face=face_bad, scene=_scene_boxes(ctx, edl, item),
                          mark=mark if mark is not None else bmark, pin=pin,
                          obstacles=source_words)
        if found:
            patch, real, params, rep = found
            old = item.get("params") or {}
            pspec = spec.get("params") or {}
            changes = ", ".join(
                f"{k} {_fmt(old.get(k, _implicit(k, pspec.get(k) or {})))} → {_fmt(params.get(k))}"
                for k in sorted(patch))
            if item.get("box"):
                dx = (real[0] + real[2] - box[0] - box[2]) / 2.0
                dy = (real[1] + real[3] - box[1] - box[3]) / 2.0
                b = item["box"]
                item["box"] = [round(min(max(v + (dx if i % 2 == 0 else dy), 0.0), 1.0), 4)
                               for i, v in enumerate(b)]
            item["params"] = params
            place = keepout.where_label(real, zones) if face_bad else ""
            notes.append(f"KEEP-OUT: it {' and '.join(why)}, so it moved"
                         + (f" {place}" if place else "") + f" ({changes})."
                         + (" Pass allow_face_overlap=true only for a deliberate design over "
                            "the face." if face_bad else ""))
            box = real
        else:
            face = (f" (it draws y {box[1]:.2f}-{box[3]:.2f}; the face spans y "
                    f"{hit['face'][1]:.2f}-{hit['face'][3]:.2f})" if face_bad and hit.get("face") else "")
            where_to = ("no clear zone fits it — above the head, below the chin or beside the "
                        "face — inside the 9:16 safe area" if face_bad else
                        "no placement its own y/x/size reach fits the 9:16 safe area")
            notes.append(
                f"NOTE (keep-out): it {' and '.join(why)}{face}, and {where_to} (6% side "
                "margins, the right 12% clear between y 0.5 and 0.85, nothing below y 0.80, "
                "the corner mark's box top-right). "
                + (f"Its {pin} {_fmt((item.get('params') or {}).get(pin))} is yours, so "
                   "it was not shrunk. " if pin else "")
                + "It stays where it is: make it smaller or shorter"
                + (", put it on a moment where the face is elsewhere, use "
                   "layer='behind_subject' for type behind the speaker, or pass "
                   "allow_face_overlap=true if covering the face is deliberate." if face_bad
                   else " (or change its copy)."))
    elif allow and issues:
        notes.append("NOTE (keep-out): kept as designed (allow_face_overlap), but it "
                     + " and ".join(keepout.ISSUE_TEXT[i] for i in issues) + ".")
    if bmark is not None and keepout.on_mark(box, bmark) and not allow:
        notes.append(_mark_warning(item, box, bmark, False))
    _set_footprint(item, keepout.cover_box(rep, times) or box, zones, W, H, edl=edl)
    # the INK bounds (type and plates, not soft scrims) are what the safe
    # area and the face are compared with, so they are what the reply reports
    return "".join("\n" + n for n in notes), _where(box)


# ── caption integrity ─────────────────────────────────────────────────────
# Captions and graphics share one stage (worker/caption_carry.py): with
# mute_captions unset a graphic hides only the spoken words it shows and the
# rest stay captioned, moved clear of it. Showcase review found the ways a
# sound-off viewer still loses speech: an explicit whole-window mute over
# words the graphic does not carry (a '140 characters' counter over "flying
# cars and all we got was"), and a speech-replacing graphic on the caption
# band with no clear band left beside the face. A kicker typed from memory
# ("so we can deal in") contradicting the audio ("so that we can deal in")
# is the third. All are cheap transcript comparisons. They never refuse a
# write: the reply NOTEs what the viewer would miss and the fix.

_tokens = caption_carry.tokens
_FUNCTION_WORDS = caption_carry.FUNCTION_WORDS
_graphic_lines = caption_carry.graphic_lines
_said = caption_carry._said
# Below this share of the spoken content words on the graphic, a caption
# mute hides the speech rather than replacing it.
MUTE_CARRY_MIN = 0.5
# A graphic line this close to a transcript phrase (difflib ratio over word
# tokens) but not equal to it is a paraphrase of what is heard.
PARAPHRASE_RATIO = 0.75
PARAPHRASE_NEAR_S = 3.0


def _runs_said(words, gap=0.5):
    """'a b … c d' for word dicts, a break wherever speech pauses."""
    runs, cur = [], []
    for w in words:
        if cur and float(w["t0"]) - float(cur[-1]["t1"]) > gap:
            runs.append(cur)
            cur = []
        cur.append(w)
    if cur:
        runs.append(cur)
    out = " … ".join(_said(r) for r in runs)
    return out if len(out) <= 140 else out[:137].rstrip() + "…"


def _mute_note(edl, index, tl, item, carried):
    """NOTE when this item's explicit whole-window mute hides speech it does
    not carry."""
    import captions as caplib
    if caplib.hook_owns_zone(item):
        return None               # the hook tier owns its zone by design
    others = dict(edl, motion=[m for m in edl.get("motion") or []
                               if m.get("id") != item.get("id")])
    words = caplib.caption_words(others, index, tl)
    s, e = float(item["start"]), float(item["end"])
    inside = [w for w in words if s <= (float(w["t0"]) + float(w["t1"])) / 2.0 <= e]
    if not inside:
        return None
    toks = [_tokens(w["w"]) for w in inside]
    content = [t for ts in toks for t in ts if t not in _FUNCTION_WORDS] or \
        [t for ts in toks for t in ts]
    missing = [t for t in content if t not in carried]
    if len(missing) < 2 or len(missing) <= len(content) * (1.0 - MUTE_CARRY_MIN):
        return None
    runs, cur = [], []
    for w, ts in zip(inside, toks):
        if ts and not any(t in carried for t in ts):
            cur.append(w)
        elif cur:
            runs.append(cur)
            cur = []
    if cur:
        runs.append(cur)
    gone = " … ".join(_said(r) for r in runs)
    if len(gone) > 140:
        gone = gone[:137].rstrip() + "…"
    first = next((w for w, ts in zip(inside, toks)
                  if any(t in carried and t not in _FUNCTION_WORDS for t in ts)), None)
    later = (f", or start it at {float(first['t0']):.2f}s where its own words begin "
             "so everything before stays captioned"
             if first is not None and float(first["t0"]) - s >= 0.4 else "")
    return (f"NOTE (captions): mute_captions=true no longer hides speech a graphic does "
            f"not show (every heard word reaches the screen once): this one carries only "
            f"{len(content) - len(missing)} of the {len(content)} words that matter in what "
            f"is said over {s:g}-{e:g}s, so \"{gone}\" stay captioned beside it — two "
            f"texts at once. Leave mute_captions unset (the default; the same captions). "
            f"Or carry those exact words on it (e.g. a kicker/label built from the "
            f"transcript){later}.")


def _word_level_notes(edl, index, tl, item, canvas=None):
    """NOTEs for a graphic whose captions keep running (mute_captions unset
    or false): the words it leaves muted for want of a clear band, the
    captions it leaves overlapping it, and where the rest moved (the caption
    plan, worker/caption_carry.py, over its stored footprint). Nothing for
    the opening hook-tier title: it owns its zone, the captions wait until
    it exits (captions.hook_owns_zone; the write says HOOK)."""
    import captions as caplib
    if caplib.hook_owns_zone(item):
        return []
    rep = caplib.caption_plan(edl, index, tl, canvas=canvas).report.get(item.get("id"))
    if not rep:
        return []
    s, e = float(item["start"]), float(item["end"])
    box = rep.get("box")
    notes = _reading_notes(item, rep)
    if box is None:
        # not measured here (no footprint): the render measures it before it
        # places the captions, so there is nothing true to say
        return notes
    draws = (f" (by its estimated box it draws y {box[1]:.2f}-{box[3]:.2f}; the render "
             "measures it)" if rep.get("estimated") else
             f" (it draws y {box[1]:.2f}-{box[3]:.2f})")
    # A graphic up long before the words it shows (a counter running under
    # the setup of its punchline) takes the caption band from that setup:
    # starting it on its own words gives the setup back its captions.
    first = min((float(w["t0"]) for w in rep.get("carried") or []), default=None)
    later = (f", or start it at {first:.2f}s where its own words begin so the words "
             "before them are captioned as usual"
             if first is not None and first - s >= 0.4 else "")
    if rep["muted"] and caption_carry.mode(item) != caption_carry.MODE_HERO:
        notes.append(
            f"NOTE (captions): no caption band is clear of this graphic{draws} and the "
            f"speaker's face over {s:g}-{e:g}s, so the words it does not show are muted: "
            f"a sound-off viewer never reads \"{_runs_said(rep['muted'])}\". Move it off "
            f"the caption band (its y param, e.g. above the head or in the top band) so "
            f"those words stay captioned beside it, or carry them on it{later}.")
    elif rep["kept"]:
        notes.append(
            f"NOTE (captions): it sits on the caption band{draws} and no band clear of it "
            f"and of the speaker's face is left over {s:g}-{e:g}s, so the captions "
            f"\"{_runs_said(rep['kept'])}\" stay on their band and touch it. Make it smaller "
            f"or move it off the caption band (its y param) so they read clear of it{later}.")
    elif rep["placed"] and abs(rep["placed"]["y"] - rep["placed"]["normal_y"]) >= 0.05:
        where = rep["placed"]
        notes.append(
            f"Captions for the words it does not show move to y≈{where['y']:.2f} while it "
            f"is up{draws}; the words it shows leave the captions.")
    return notes


# The shortest graphic the one-reading-path note will suggest ending at.
YIELD_FIX_MIN_S = 0.8


def _reading_notes(item, rep):
    """NOTE for a graphic that shows part of a phrase (the caption plan,
    worker/caption_carry.py): the words of that phrase said while it is up
    that it does not print stay CAPTIONED beside it — every heard word
    reaches the screen once; a lockup no longer sets them as micro bridge
    rows inside itself. Names them, and the end that keeps the graphic to
    its own words."""
    frm = rep.get("owns_from")
    muted = {caption_carry.said_key(w) for w in rep.get("muted") or []}
    words = [w for r in rep.get("captioned") or [] for w in r
             if caption_carry.said_key(w) not in muted]     # (muted ones get their own NOTE)
    if frm is None or not words or caption_carry.mode(item) == caption_carry.MODE_ALL:
        return []
    e = float(item["end"])
    ends = [float(w["t1"]) for w in rep.get("carried") or []]
    last = max(ends) if ends else frm
    end_at = last + 0.3 if ends else frm + 0.6
    # the end that leaves the next words to the captions alone is before
    # the first one's midpoint
    nxt = [(float(w["t0"]) + float(w["t1"])) / 2.0 for w in words
           if float(w["t0"]) >= last - 0.05]
    if nxt:
        end_at = min(end_at, min(nxt) - 0.02)
    end = (f" To keep it to its own words, end it at {end_at:.2f}s."
           if float(item["start"]) + YIELD_FIX_MIN_S - 1e-3 <= end_at < e - 0.02 else "")
    kind = "rows" if caption_carry.reads_phrase(item) else "text"
    return [f"Captions carry the words of this phrase its {kind} leave out, beside it while "
            f"it is up (every heard word reaches the screen once): "
            f"\"{_runs_said(words)}\". To design them yourself, put those exact words in "
            f"its {kind}.{end}"]


def _unsaid_row_notes(item):
    """NOTE for lockup rows that quote the speech but print a word nobody
    says there ("supersonic jets" over "supersonic aviation"): viewers hear
    one and read the other (the item's reading marks unspoken words)."""
    rd = item.get("reading") or {}
    out = []
    for r, (row, times) in enumerate(zip(caption_carry.display_rows(item),
                                         rd.get("rows") or [])):
        if not any(t is not None for t in times):
            continue
        unsaid = [w for w, t in zip(row, times)
                  if t is None and any(caption_carry.is_content(x) for x in _tokens(w))]
        if unsaid:
            out.append(f"row {r + 1} \"{' '.join(row)}\" prints "
                       + ", ".join(f"'{w}'" for w in unsaid))
    if not out:
        return []
    return ["NOTE (captions): " + "; ".join(out) + " — not said there, while the rest of "
            "the row is: viewers hear one thing and read another. Quote the transcript "
            "(get_kept_transcript) word for word."]


def _verbatim(g, span):
    """Does graphic token list ``g`` quote ``span`` [(token, clipped)]
    exactly, allowing it to keep or drop words a cut clipped?"""
    j = 0
    for t, clipped in span:
        if j < len(g) and t == g[j]:
            j += 1
        elif not clipped:
            return False
    return j == len(g)


def _paraphrase_notes(edl, index, tl, item, lines):
    """NOTEs for graphic lines that nearly quote nearby speech."""
    import difflib
    import captions as caplib
    s, e = float(item["start"]), float(item["end"])
    words = caplib.heard_words(edl, index, tl, s - PARAPHRASE_NEAR_S, e + PARAPHRASE_NEAR_S)
    flat = [(t, i) for i, w in enumerate(words) for t in _tokens(w["w"])]
    seq = [t for t, _i in flat]
    clip = [(t, bool(words[i].get("clipped"))) for t, i in flat]
    notes = []
    for key, text in lines:
        g = _tokens(text)
        if not 3 <= len(g) <= 16 or len(seq) < 2:
            continue
        best = (0.0, 0, 0)
        for n in range(max(2, len(g) - 2), len(g) + 3):
            for i in range(0, len(seq) - n + 1):
                if _verbatim(g, clip[i:i + n]):
                    best = (1.0, i, n)
                    break
                r = difflib.SequenceMatcher(None, g, seq[i:i + n], autojunk=False).ratio()
                if r > best[0]:
                    best = (r, i, n)
            if best[0] >= 1.0:
                break
        r, i, n = best
        if r >= 1.0 or r < PARAPHRASE_RATIO:
            continue
        span = words[flat[i][1]:flat[i + n - 1][1] + 1]
        quote = _said(span)
        notes.append(
            f"NOTE (captions): {key} \"{' '.join(text.split())}\" paraphrases what is said at "
            f"{float(span[0]['t0']):.2f}-{float(span[-1]['t1']):.2f}s (\"{quote}\"); viewers "
            f"hear one and read the other. Quote the transcript exactly, e.g. "
            f"{key}=\"{quote}\".")
    return notes


def _caption_integrity_notes(ctx, edl, item):
    """Deterministic caption-integrity NOTEs for one written motion item
    ('' when it is fine, there is no transcript, or anything goes wrong —
    a lint never blocks the edit it comments on)."""
    index = getattr(ctx, "index", None) or {}
    if not index.get("words") or not edl.get("keep"):
        return ""
    try:
        from timeline import Timeline
        tl = Timeline(edl["keep"], edl.get("inserts") or [], edl.get("speed"))
        lines = _graphic_lines(item)
        notes = []
        caps = edl.get("captions")
        if isinstance(caps, dict) and caps.get("mode") == "from_transcript":
            if caption_carry.mode(item) == caption_carry.MODE_ALL:
                carried = {t for _k, v in lines for t in _tokens(v)}
                note = _mute_note(edl, index, tl, item, carried)
                if note:
                    notes.append(note)
            notes += _word_level_notes(edl, index, tl, item,
                                       canvas=_canvas_size(ctx, edl))
        if not motion_templates.persistent(item):
            # a standing headline is a third-person claim, not a quote
            notes += _paraphrase_notes(edl, index, tl, item, lines)
            if caption_carry.reads_phrase(item):
                notes += _unsaid_row_notes(item)
    except Exception as e:  # noqa: BLE001
        print(f"[motion] caption integrity check skipped: {str(e)[:160]}", flush=True)
        return ""
    return "".join("\n" + n for n in notes)


def _number_landing(ctx, edl, item, prog):
    """Land a number graphic on its spoken number (worker/number_reveal.py):
    (changed, reply text). Never blocks the write it comments on."""
    try:
        import number_reveal
        local = number_reveal.local_landing(item)
        changed, note = number_reveal.land(edl, getattr(ctx, "index", None) or {}, item, prog)
    except Exception as e:  # noqa: BLE001
        print(f"[motion] number landing skipped: {str(e)[:160]}", flush=True)
        return False, ""
    note = "\n".join(n for n in (local, note) if n)
    return bool(changed or local), ("\n" + note if note else "")


# ── the window: its first visible word and the cut (round 4 judging) ──────
# Jobs' 'lisa' lockup started at 14.6 s but drew its first word at 14.99 s
# ('paper': 32.34 -> 33.04), so the band above the card sat empty under an
# invisible graphic. Thiel's thesis cleared at 20.45, the shot jumped at
# 20.52 and the typewriter's plate arrived at 20.62: three events in 170 ms
# read as choppy. The rules: a word-timed item's window starts on its first
# visible word, and an entrance or exit within SNAP_CUT_S of a cut moves
# onto the cut frame so the change is one event — never moving a
# word-timed reveal off its word by more than that (caption_carry.
# READING_SNAP_S shows a word that close after the window's start at the
# start). A number graphic keeps its entrance on its spoken number
# (number_reveal); only its exit snaps.
SNAP_CUT_S = 0.15
SNAP_SAY_S = 0.02            # a snap under a frame is made, not reported
FIRST_WORD_MIN_S = 0.04
SNAP_MIN_ITEM_S = 0.3


def _program_cuts(ctx, edl):
    """Program seconds where the picture changes: the timeline's cuts (keep
    joins that skip source time, insert edges), the index's camera cuts
    inside kept spans, and picture-card edges (a layout change)."""
    cuts = set()
    try:
        import timeline as timeline_mod
        tl = timeline_mod.Timeline(edl.get("keep") or [], edl.get("inserts") or [],
                                   edl.get("speed") or [])
        cuts.update(round(c, 3) for c in timeline_mod.cut_points(tl))
        prog = float(tl.out_duration)
        for sh in (getattr(ctx, "index", None) or {}).get("shots") or []:
            try:
                t = tl.src_to_out(float(sh["start"]))
            except (KeyError, TypeError, ValueError):
                continue
            if t is not None and 1e-3 < t < prog - 1e-3:
                cuts.add(round(float(t), 3))
        for cd in ((edl.get("effects") or {}).get("picture_cards") or []):
            for k in ("start", "end"):
                try:
                    v = float(cd[k])
                except (KeyError, TypeError, ValueError):
                    continue
                if 1e-3 < v < prog - 1e-3:
                    cuts.add(round(v, 3))
    except Exception as e:  # noqa: BLE001 — a snap never blocks a write
        print(f"[motion] cut snap skipped: {str(e)[:160]}", flush=True)
    return sorted(cuts)


def _number_timed(item):
    """A number graphic whose entrance lands on its spoken number."""
    tpl = item.get("template")
    if tpl == "counter":
        return True
    if tpl == "word_slam":
        try:
            import number_reveal
            return bool(number_reveal._slam_figure((item.get("params") or {}).get("text")))
        except Exception:  # noqa: BLE001
            return False
    return False


def _shift_unspoken_at(item, d):
    """Keep a lockup's unspoken rows on their program moment when its start
    moves by +d seconds (their 'at' is item-relative)."""
    rows = (item.get("params") or {}).get("rows")
    if not isinstance(rows, list):
        return
    for row in rows:
        if not isinstance(row, dict):
            continue
        at = str(row.get("at") or "").strip()
        if not at:
            continue
        try:
            v = float(at)
        except ValueError:
            continue
        row["at"] = f"{max(0.0, v - d):.3f}".rstrip("0").rstrip(".") or "0"


def _last_reveal(item):
    """Program second of a word-timed item's last reveal, or None."""
    r = caption_carry.lockup_reveals(item) or caption_carry.onset_reveals(item)
    if not r:
        return None
    return float(item["start"]) - float(item.get("phase_s") or 0.0) + max(r)


def _on_first_word(ctx, edl, item):
    """Start a word-timed item (a lockup, marker_text with a reading) on its
    first visible word. Mutates ``item``; returns the reply line ('' when it
    already starts there)."""
    fr = caption_carry.first_reveal(item)
    if fr is None or fr <= FIRST_WORD_MIN_S or item.get("phase_s"):
        return ""
    s, e = float(item["start"]), float(item["end"])
    new_s = round(s + fr, 3)
    if e - new_s < SNAP_MIN_ITEM_S:
        return ""
    item["start"] = new_s
    _shift_unspoken_at(item, new_s - s)
    _attach_reading(ctx, edl, item)
    return (f"\nWINDOW: starts on its first visible word at {new_s:g}s, not {s:g}s — "
            f"nothing of it showed for the first {new_s - s:.2f}s.")


def _cover_at_open(item):
    """A cover headline (worker/cover.py) IS the opening frame: one started
    within cover.COVER_START_S starts at 0, so frame 0 (the thumbnail a feed
    shows) carries it complete. Mutates ``item``; returns the reply line."""
    import cover
    if not cover.is_cover(item):
        return ""
    s = float(item.get("start") or 0.0)
    if 1e-6 < s <= cover.COVER_START_S + 1e-6:
        item["start"] = 0.0
        return (f"\nCOVER: starts at 0, not {s:g}s — frame 0 is the cover (the thumbnail "
                "a feed shows before anyone presses play).")
    return ""


def _snap_to_cuts(ctx, edl, item, prog):
    """Move an entrance or exit within SNAP_CUT_S of a cut onto the cut.
    Mutates ``item``; returns the reply line ('' when nothing moved). A cover
    headline at 0 keeps its entrance on frame 0 (only its exit snaps)."""
    import cover
    if motion_templates.persistent(item) or item.get("phase_s"):
        return ""
    cuts = _program_cuts(ctx, edl)
    if not cuts:
        return ""
    s, e = float(item["start"]), float(item["end"])

    def near(t):
        c = min(cuts, key=lambda x: abs(x - t))
        return c if 1e-3 < abs(c - t) <= SNAP_CUT_S + 1e-6 else None
    bits = []
    word_timed = caption_carry.reads_onsets(item)
    opens = cover.is_cover(item) and s <= 1e-6
    c = near(s) if not _number_timed(item) and not opens else None
    if c is not None and e - c >= SNAP_MIN_ITEM_S:
        item["start"] = round(c, 3)
        if word_timed:
            _shift_unspoken_at(item, c - s)
            _attach_reading(ctx, edl, item)
        if abs(c - s) >= SNAP_SAY_S:
            bits.append(f"entrance {s:g} → {c:g}s")
    c = near(e)
    s2 = float(item["start"])
    if c is not None and c - s2 >= SNAP_MIN_ITEM_S and c <= prog + 1e-6:
        last = _last_reveal(item) if word_timed else None
        if last is None or c >= last + 0.1:
            item["end"] = round(c, 3)
            if abs(c - e) >= SNAP_SAY_S:
                bits.append(f"exit {e:g} → {c:g}s")
    if not bits:
        return ""
    return (f"\nCUT-SNAP: {' and '.join(bits)}, onto the cut so the change reads as one "
            "event (never more than "
            f"{SNAP_CUT_S:g}s off its word).")


# ── type tiers: display (default), payoff, hero ──────────────────────────
# Judged Oct 2026 (round 4): the strongest references set ONE hero word per
# short at 20-30% of the frame height, behind the speaker's head; our
# largest type (ENOUGH) was ~13%, laid over him. And the payoff ('140' alone,
# plain white) was not the short's largest, accented lockup. word_slam's
# ``tier``: 'hero' is the giant word, behind the subject by default (a
# measured matte) and, where no matte can be had, drawn above the picture at
# the display tier and kept off the face like any slam (the safe fallback);
# 'payoff' locks the number and its noun up together in the accent.
# Both are OPTIONAL: the agent reaches for them where the moment earns it.

def _tier(params):
    return str((params or {}).get("tier") or "display")


def _hero_fallback(ctx, edl, item, why):
    """Draw a hero word whose matte cannot be measured above the picture at
    the display tier, re-probed and kept off the face. Mutates ``item``;
    returns (error, where-note, reply line)."""
    reason = " ".join(str(why or "").replace("REJECTED:", "").split())[:220].rstrip(" .")
    item["layer"] = "above_captions"
    item.pop("behind", None)
    try:
        item["params"] = motion_templates.check_params(
            item["template"], dict(item.get("params") or {}, tier="display"),
            html=item.get("html"))
    except ValueError as e:
        return f"REJECTED: {e}", "", ""
    err, where, _bbox, rep = _probe_full(ctx, edl, item)
    if err:
        return err, "", ""
    keep_note, moved = _keep_out(ctx, edl, item, rep)
    return None, moved or where, (
        "\nHERO FALLBACK: the hero tier sits behind the speaker, and it cannot go there "
        f"here ({reason}). It is drawn above the picture at the display tier instead, kept "
        "clear of the face." + keep_note)


_HERO_OFF_NOTE = ("\nHERO: the hero tier is a word behind the speaker; on layer '{layer}' it "
                  "would be a word up to 30% of the frame height over the picture, so it is a "
                  "display slam. Leave layer unset for the hero.")


def _store_hero_front(ctx, edl, item):
    """Measure where a hero word that went behind the speaker would sit as
    a face-safe display slam above the picture (the _hero_fallback placement,
    on a copy) and store it on its mask (SubjectMatte.fallback): a render
    that cannot composite it behind the subject draws it there
    (motion_layer.hero_front) instead of a giant word over the face."""
    if not item.get("behind"):
        return
    alt = json.loads(json.dumps(item))
    alt.pop("behind", None)
    alt.pop("footprint", None)
    try:
        err, _where, note = _hero_fallback(ctx, edl, alt, "")
    except Exception as e:  # noqa: BLE001 — the render then leaves it out
        print(f"[motion] hero fallback placement skipped: {str(e)[:160]}", flush=True)
        return
    if err or "NOTE (keep-out): it covered" in note:
        # no face-safe place for it above the picture: the render leaves it
        # out rather than draw it over the face
        return
    p = alt.get("params") or {}
    place = {k: p[k] for k in ("x", "y", "width") if isinstance(p.get(k), (int, float))}
    if place:
        item["behind"] = dict(item["behind"], fallback=place)


HERO_Y_DEFAULT = 0.3


def _camera_at(ctx, edl):
    """t -> (z, x0, y0): the shared camera's zoom and the top-left of its
    viewport (frame fractions) at program second t (renderer.zoom_state_at
    on the zooms as the render plays them). A behind_subject graphic is
    composited BEFORE the zoom stage, so its frame fractions are pre-zoom:
    a point p shows at (p - x0) * z."""
    import renderer
    from timeline import Timeline
    tl = Timeline(edl["keep"], edl.get("inserts") or [], edl.get("speed") or [])
    zooms = keepout.camera_zooms(edl, getattr(ctx, "index", None) or {}, tl)
    size, dur = _canvas_size(ctx, edl), float(tl.out_duration)

    def at(t):
        z, cx, cy = renderer.zoom_state_at(zooms, t, dur, size=size)
        z = max(1.0, float(z))
        return z, (1.0 - 1.0 / z) * cx, (1.0 - 1.0 / z) * cy
    return at


def _hero_y(ctx, edl, item):
    """Head height over the item's window (pre-zoom frame fraction, as a
    behind_subject graphic is drawn): where a hero word behind the speaker
    reads as depth — the head crosses the middle of its letters. The median
    eye line of the largest face per moment, else HERO_Y_DEFAULT."""
    try:
        W, H = _canvas_size(ctx, edl)
        track = keepout.face_track(edl, getattr(ctx, "index", None) or {}, W, H,
                                   float(item["start"]), float(item["end"]),
                                   measure=_face_measure(ctx)) \
            if getattr(ctx, "has_main_video", True) else []
        cam = _camera_at(ctx, edl) if track else None
        ys = []
        for t, faces in track:
            if not faces:
                continue
            f = max(faces, key=lambda b: (b[2] - b[0]) * (b[3] - b[1]))
            z, _x0, y0 = cam(t)
            # the face track is what the viewer sees (after the zoom)
            ys.append(y0 + (f[1] + 0.42 * (f[3] - f[1])) / z)
        ys.sort()
        if ys:
            return round(min(0.62, max(0.16, ys[len(ys) // 2])), 3)
    except Exception as e:  # noqa: BLE001
        print(f"[motion] hero height skipped: {str(e)[:160]}", flush=True)
    return HERO_Y_DEFAULT


# A hero word keeps this margin from the frame's sides once the camera's
# zoom has scaled it (it is drawn before the zoom).
HERO_EDGE = 0.03
HERO_BAND = 0.94          # the band at width 0.85 (word_slam.html)


def _hero_fit(ctx, edl, item):
    """Narrow (and re-centre) a hero word behind the speaker so the camera's
    zoom over its window never pushes its letters past the frame's sides:
    the band must sit inside every moment's viewport, HERO_EDGE in. Mutates
    item['params'] (width, x); returns the reply line ('' when it fits)."""
    try:
        cam = _camera_at(ctx, edl)
        s, e = float(item["start"]), float(item["end"])
        n = max(2, int((e - s) / 0.1) + 1)
        lo, hi, zmax = 0.0, 1.0, 1.0
        for i in range(n):
            z, x0, _y0 = cam(s + (e - s) * i / (n - 1))
            lo, hi, zmax = max(lo, x0 + HERO_EDGE / z), min(hi, x0 + (1.0 - HERO_EDGE) / z), max(zmax, z)
        if zmax <= 1.005 or hi <= lo:
            return ""
        p = item.get("params") or {}
        width = float(p.get("width") or 0.85)
        x = float(p.get("x") or 0.5)
        band = HERO_BAND * min(1.0, width / 0.85)
        if x - band / 2 >= lo - 1e-4 and x + band / 2 <= hi + 1e-4:
            return ""
        band = min(band, hi - lo)
        width = round(max(0.4, min(width, 0.85 * band / HERO_BAND)), 3)
        band = HERO_BAND * width / 0.85
        x = round(min(0.7, max(0.3, min(max(x, lo + band / 2), hi - band / 2))), 3)
        item["params"] = dict(p, width=width, x=x)
        return (f"\nHERO: the camera zooms to {zmax:.2f}x over its window and it is drawn "
                f"before the zoom, so it is set narrower (width {width:g}, x {x:g}) to keep its "
                "letters inside the frame.")
    except Exception as ex:  # noqa: BLE001
        print(f"[motion] hero fit skipped: {str(ex)[:160]}", flush=True)
        return ""


# The hook tier is the OPENING title: one per short, starting by this
# program second (captions.HOOK_ZONE_START_S).
HOOK_TIER_START_S = 1.5
# ... and holding the captions back no longer than this (the judged hooks
# were ~2 s; every second past the hook line is speech a sound-off viewer
# never reads).
HOOK_TIER_LONG_S = 3.0


def _tier_notes(ctx, edl, item):
    """Advisory lines for the hook, hero and payoff tiers, and the cover
    headline (worker/cover.py)."""
    import cover
    tier = _tier(item.get("params"))
    if tier not in ("hook", "hero", "payoff") and not cover.is_cover(item):
        return []
    others = [m for m in edl.get("motion") or []
              if isinstance(m, dict) and m.get("id") != item.get("id")
              and not motion_templates.persistent(m)
              and not str(m.get("template") or "").startswith("caption")]
    if cover.is_cover(item):
        return cover.notes(item, others)
    out = []
    if tier == "hook":
        twin = [m["id"] for m in others if m.get("template") == "word_slam"
                and _tier(m.get("params")) == "hook"]
        if twin:
            out.append(f"NOTE (tier): '{twin[0]}' is already this short's hook title; the hook "
                       "tier is the ONE opening headline. Make one of them a display slam.")
        covered = [m["id"] for m in others if cover.is_cover(m)
                   and float(m.get("end") or 0.0) > float(item.get("start") or 0.0) + 0.05]
        if covered:
            out.append(f"NOTE (cover): '{covered[0]}' is this short's cover headline, the "
                       "opening title already; a hook title over its window is a second "
                       "headline. Remove this one, or start it as a display slam after the "
                       "cover ends.")
        if float(item.get("start") or 0.0) > HOOK_TIER_START_S + 1e-6:
            out.append(f"NOTE (tier): the hook tier is the opening title (start it by "
                       f"{HOOK_TIER_START_S:g}s); at {float(item['start']):g}s it is only a big "
                       "slam that does not own its zone. Use the display tier here.")
        elif item.get("mute_captions") is not False:
            out.append("HOOK: the captions wait until it exits (it owns its zone, so the first "
                       "seconds have one reading task); mute_captions=false keeps them running "
                       "beside it.")
            held = float(item.get("end") or 0.0) - float(item.get("start") or 0.0)
            if held > HOOK_TIER_LONG_S + 1e-6:
                out.append(f"NOTE (tier): it holds the captions back for {held:.1f}s — a "
                           "sound-off viewer reads none of the speech under it. End it with "
                           f"the hook line (about 1.5-{HOOK_TIER_LONG_S:g}s), or set "
                           "mute_captions=false.")
        return out
    if tier == "hero":
        twin = [m["id"] for m in others if _tier(m.get("params")) == "hero"]
        if twin:
            out.append(f"NOTE (tier): '{twin[0]}' is already this short's hero word; the "
                       "references set ONE per short. Make one of them a display slam.")
        return out
    try:
        W, H = _canvas_size(ctx, edl)
        ar = caption_carry.frame_ar(W, H)
        mine = caption_carry.footprint_box(item, ar)
        if not mine:
            return out
        h = mine[3] - mine[1]
        taller = []
        for m in others:
            b = caption_carry.footprint_box(m, ar)
            if not b or m.get("layer") == "behind_subject":
                continue
            bh = b[3] - b[1]
            if m.get("template") == "list_build":
                # an accumulating list is rows, not one lockup: what competes
                # with the payoff is an item set two lines deep at the list's
                # type size (a five-row list is tall in small type)
                p = m.get("params") or {}
                fs = keepout.list_layout(p, ar)[0]
                role = str(p.get("role") or "condensed")
                bh = min(bh, 2 * fs * keepout.LINE_H.get(role, 0.92))
            if bh > h + 0.005:
                taller.append((bh, m["id"]))
        if taller:
            th, tid = max(taller)
            out.append(f"NOTE (payoff): '{item['id']}' draws {h:.2f} of the frame height but "
                       f"'{tid}' draws {th:.2f} — the payoff is the short's largest lockup. "
                       f"Widen it (width) or bring '{tid}' down.")
    except Exception as e:  # noqa: BLE001
        print(f"[motion] payoff check skipped: {str(e)[:160]}", flush=True)
    return out


# ── series: parallel graphics share one size (motion_look.series_runs) ────

def _attach_series(edl, items):
    """Hand every member of a parallel run its series (MotionItem.series on
    the item dicts the probe builds from and the EDL stores). Returns each
    item's series as it was before ({id: json})."""
    before = {m.get("id"): json.dumps(m.get("series"), sort_keys=True)
              for m in items or [] if isinstance(m, dict)}
    try:
        motion_look.attach_series(items)
    except Exception as e:  # noqa: BLE001 — a series never blocks a write
        print(f"[motion] series skipped: {str(e)[:160]}", flush=True)
    return before


def _series_refresh(edl, item, before=None):
    """After the write: the run ``item`` belongs to, the stored boxes of the
    siblings whose series changed marked for re-measuring (their size
    follows the series), and the reply line."""
    try:
        items = edl.get("motion") or []
        motion_look.attach_series(items)
        for m in items:
            # a sibling's size follows its series: a changed one is measured
            # again before captions are placed around it
            if isinstance(m, dict) and m.get("id") != item.get("id") \
                    and isinstance(m.get("footprint"), dict) \
                    and json.dumps(m.get("series"), sort_keys=True) \
                    != (before or {}).get(m.get("id"), "null"):
                m["footprint"] = dict(m["footprint"], estimated=True)
        ser = item.get("series")
        if not ser:
            return ""
        ids = ser.get("ids") or []
        line = (f"\nSERIES: {', '.join(ids)} are one parallel run — they share one type size "
                "per line, one baseline and one column, so no member's label jumps in size.")
        mine = item.get("params") or {}
        off = [m["id"] for m in items if isinstance(m, dict) and m.get("id") in ids
               and m.get("id") != item.get("id")
               and any(abs(float((m.get("params") or {}).get(k, 0) or 0)
                           - float(mine.get(k, 0) or 0)) > 0.011 for k in ("y", "x", "width"))]
        if off:
            line += (f" NOTE (series): {', '.join(off)} sit at another y/x/width than "
                     f"'{item['id']}'; give the run one placement.")
        return line
    except Exception as e:  # noqa: BLE001
        print(f"[motion] series note skipped: {str(e)[:160]}", flush=True)
        return ""


def _look_notes(ctx, edl, item, filled):
    """The Look lines: what the short's Look filled in, and the coherence
    advisories (motion_look.coherence_notes) plus the tiers'."""
    out = []
    try:
        if filled:
            out.append("LOOK: from the short's Look: " + ", ".join(
                f"{k} {v}" for k, v in sorted(filled.items())) + ".")
        out += motion_look.coherence_notes(edl, item)
        out += _tier_notes(ctx, edl, item)
    except Exception as e:  # noqa: BLE001 — advice never blocks the write
        print(f"[motion] look check skipped: {str(e)[:160]}", flush=True)
    return "".join("\n" + n for n in out)


# ── phrase_build hygiene ──────────────────────────────────────────────────
# Cap a lockup at MAX_SIZE_LEVELS distinct row sizes: the closest pair (by
# ratio) merges at its geometric mean until it fits. The page applies the
# same merge (phrase_build.html) to an EDL written before this rule.
MAX_SIZE_LEVELS = 3


def size_levels(sizes, cap=MAX_SIZE_LEVELS):
    """{size: level} mapping each row size (rounded to 0.01) onto at most
    ``cap`` levels."""
    vals = sorted({round(float(v), 2) for v in sizes if float(v) > 0})
    lv = [(v, [v]) for v in vals]
    while len(lv) > cap:
        k = min(range(len(lv) - 1), key=lambda i: (lv[i + 1][0] / lv[i][0], i))
        (a, ma), (b, mb) = lv[k], lv[k + 1]
        lv[k:k + 2] = [(round((a * b) ** 0.5, 2), ma + mb)]
    return {m: v for v, ms in lv for m in ms}


def _cap_size_levels(item):
    """Merge a phrase_build's row sizes down to MAX_SIZE_LEVELS (in place);
    returns the reply line."""
    if item.get("template") != "phrase_build":
        return ""
    rows = (item.get("params") or {}).get("rows") or []
    sizes = []
    for r in rows:
        try:
            sizes.append(min(4.0, max(0.2, float(str(r.get("size") or 1)))))
        except (TypeError, ValueError):
            sizes.append(1.0)
    if len({round(v, 2) for v in sizes}) <= MAX_SIZE_LEVELS:
        return ""
    lv = size_levels(sizes)
    before = [f"{v:g}" for v in sizes]
    for r, v in zip(rows, sizes):
        r["size"] = f"{lv[round(v, 2)]:g}"
    return (f"\nSIZES: {len(set(before))} size levels ({', '.join(before)}) merged to "
            f"{MAX_SIZE_LEVELS} ({', '.join(r['size'] for r in rows)}): a lockup reads as a "
            "designed ladder up to 3 sizes, a pile past that.")


# ── the persistent headline band (motion_templates.persistent) ────────────
# Judged Oct 2026: in card and letterbox layouts the band above the picture
# sat empty for 5-6 s stretches between hero lockups; the references keep a
# standing claim headline there that hero lockups replace and hand back. A
# persistent template holds that band for the program and yields it at
# render time (motion_layer.yield_windows). The write contract keeps it a
# headline: one at a time, long enough to be a layout element, never muting
# captions, one accent span, and placed in the free band when no y is given.
HEADLINE_MIN_S = 4.0
# The 9:16 feed header (account row, audio chip) sits over the top ~8%.
HEADLINE_SAFE_TOP = 0.085
HEADLINE_SAFE_TOP_FLAT = 0.05
HEADLINE_GAP = 0.012          # clear space kept above the card / picture
HEADLINE_MIN_BAND = 0.06
# A headline that starts this close to the program's start opens it: it is
# the hook on frame 0, the thumbnail, so it is written complete there
# (entrance 'none') unless the editor passed an entrance — the template's
# default fade left the band empty on frame 0 and half-faded for ~0.3 s
# (final review, round 7 Jobs; hooks-retention: the first frame is never
# half-faded, no fade-in).
HEADLINE_OPENS_S = 0.05
_ACCENT_RE = re.compile(r"\*[^*]+\*")


def _letterbox_top(edl, s, e, W, H, src=None):
    """Top of the letterboxed main picture over program window [s, e] (frame
    fraction; the highest it reaches), or None when the picture fills the
    top of the frame there. With the source size it is where the picture
    really lands — a 'pad'/'pad_blur' fit of a landscape source leaves bars
    above it with or without a frame.picture rect, and a focus_track shot in
    'crop' fills the frame — sampled at every keep segment and focus edge
    in the window; without it, the frame.picture rect."""
    frame = edl.get("frame") or {}
    pic = frame.get("picture")
    pic = pic if pic and len(pic) == 4 else None
    fallback = float(pic[1]) if pic and float(pic[1]) > 0.02 else None
    if not src or not edl.get("keep"):
        return fallback
    import renderer
    from timeline import Timeline
    at = _at()
    try:
        sw, sh = float(src[0]), float(src[1])
        tl = Timeline(edl["keep"], edl.get("inserts") or [], edl.get("speed") or [])
    except Exception:  # noqa: BLE001 — no geometry: the stored rect
        return fallback
    edges = []
    for span in frame.get("focus_track") or []:
        for key in ("t0", "t1"):
            try:
                edges.append(float(span[key]))
            except (KeyError, TypeError, ValueError):
                continue
    times = []
    for (a, b), off, L in zip(tl.segs, tl.offsets, tl.seg_out_len):
        pa, pb = max(off, s), min(off + L, e)
        if pb - pa < 1e-3:
            continue
        sa, sb = tl.out_to_src(pa + 1e-3), tl.out_to_src(pb - 1e-3)
        if sa is None or sb is None:
            continue
        times += [sa, (sa + sb) / 2.0, sb]
        times += [x + d for x in edges if sa < x < sb for d in (-0.02, 0.02)]
    if not times:
        return fallback
    tops = []
    for t in times:
        try:
            _src, dest = renderer.picture_mapping(
                sw, sh, W, H, at._frame_mode_at_source(edl, t),
                at._frame_focus_at_source(edl, t), pic)
        except Exception:  # noqa: BLE001
            return fallback
        tops.append(float(dest[1]))
    top = min(tops)
    return top if top > 0.02 else None


def headline_band(edl, s, e, W, H, src=None):
    """(top, bottom, what) of the free band above the picture over program
    window [s, e] (frame fractions), or None on a full-bleed frame. The
    picture is a source-fed picture card live over most of the window (the
    highest one), else the letterboxed main picture (_letterbox_top: a
    frame.picture rect or a pad fit; ``src`` is the source (w, h))."""
    tops = []
    for cd in ((edl.get("effects") or {}).get("picture_cards") or []):
        if not isinstance(cd, dict):
            continue
        try:
            a, b = float(cd["start"]), float(cd["end"])
        except (KeyError, TypeError, ValueError):
            continue
        if min(b, e) - max(a, s) < 0.5 * (e - s):
            continue
        import picture_cards
        boxes = picture_cards.card_boxes(cd)
        if boxes:
            tops.append((min(float(bx[1]) for bx in boxes), "the picture card"))
    if not tops:
        top = _letterbox_top(edl, s, e, W, H, src)
        if top is not None:
            tops.append((top, "the letterboxed picture"))
    if not tops:
        return None
    top, what = min(tops)
    return band_top(W, H), top - HEADLINE_GAP, what


def feed_top(W, H):
    """The highest any band type may reach: below the 9:16 feed header."""
    return HEADLINE_SAFE_TOP if H / max(W, 1) >= 1.6 else HEADLINE_SAFE_TOP_FLAT


def band_top(W, H):
    """The highest a band graphic may reach on a W x H frame: below the 9:16
    feed header and below the free-tier mark's reserved zone
    (keepout.watermark_zone, top-right since v6: the judged Jobs kickers at
    y 0.09-0.115 sat on the v5 one). A paid export has no mark; its zone is
    reserved all the same — the edit does not know the tier. That is the top
    of a full-width line; the mark covers the top-right only, so a short
    line may sit beside it (left of it), higher (band_type.mark_strip: the
    headline's kicker)."""
    safe = feed_top(W, H)
    try:
        mark = keepout.watermark_zone(W, H)
        safe = max(safe, float(mark[3]))
    except Exception:  # noqa: BLE001 — no geometry: the feed header alone
        pass
    return round(safe, 4)


def _persistent_contract(ctx, edl, item, items, place, passed=(), strict=True):
    """Check and place a persistent (headline) item in place. Returns
    (error or None, note). ``place``: centre it in the free band (no y was
    given). ``passed``: the params the editor gave (the write never
    overrides those); ``strict``: a claim measured smaller than the
    captions is refused (else a NOTE: an edit that leaves its type alone)."""
    s, e = float(item["start"]), float(item["end"])
    if e - s < HEADLINE_MIN_S - 1e-6:
        return (f"REJECTED: a persistent {item['template']} holds a band for the "
                f"program (or a chapter): give it at least {HEADLINE_MIN_S:g}s "
                f"(this window is {e - s:.2f}s). For a short claim use a lockup "
                "template (word_slam, phrase_build, hook_title)."), ""
    if item.get("mute_captions") is True:
        return ("REJECTED: the headline is a standing claim, not the spoken line — "
                "it never mutes captions. Leave mute_captions unset."), ""
    item.pop("mute_captions", None)
    for other in items:
        if other is item or other.get("id") == item.get("id") \
                or not motion_templates.persistent(other):
            continue
        if min(e, float(other["end"])) - max(s, float(other["start"])) > 0.05:
            return (f"REJECTED: persistent graphic '{other['id']}' already holds the "
                    f"band over {float(other['start']):g}-{float(other['end']):g}s — one "
                    "headline at a time. Change it with set_motion_graphic, or end it "
                    "before this one starts (one per chapter)."), ""
    params = item.get("params") or {}
    accents = _ACCENT_RE.findall(str(params.get("text") or ""))
    if len(accents) > 1:
        return ("REJECTED: one accent span per headline (found "
                f"{', '.join(accents)}). Star the one word or phrase the claim "
                "turns on."), ""
    W, H = _canvas_size(ctx, edl)
    video = (getattr(ctx, "index", None) or {}).get("video") or {}
    src = ((video["width"], video["height"])
           if video.get("width") and video.get("height") and not edl.get("canvas")
           else None)
    band = headline_band(edl, s, e, W, H, src=src)
    note = ""
    if place:
        if band is None:
            return ("REJECTED: a persistent headline needs a free band — a picture "
                    "card (set_picture_card) or a letterbox (frame.picture) leaves "
                    "one above the picture. On full-bleed footage use hook and beat "
                    "graphics instead, or pass y to place it deliberately."), ""
        top, bottom, what = band
        if bottom - top < HEADLINE_MIN_BAND - 1e-6:
            fix = ""
            try:
                fix = _fix_text(_headline_fix(ctx, edl, dict(item, params=dict(
                    params, y=round((top + bottom) / 2.0, 4),
                    height=round(max(0.01, bottom - top), 4))), band, card_only=True))
            except Exception as exc:  # noqa: BLE001 — the measured fix is advice
                print(f"[motion] headline fix skipped: {str(exc)[:160]}", flush=True)
            return (f"REJECTED: the band above {what} is only {bottom - top:.3f} of the "
                    f"frame height (y {top:.3f}-{bottom:.3f}); a headline needs "
                    f"{HEADLINE_MIN_BAND:g}. Lower or shrink the picture, or pass y.{fix}"), ""
        params["y"] = round((top + bottom) / 2.0, 4)
        params["height"] = round(min(0.3, bottom - top), 4)
        item["params"] = params
        note = (f"\nHEADLINE: placed in the band above {what} (y {top:.3f}-{bottom:.3f}, "
                f"centre {params['y']:g}).")
    err, type_note = _headline_type(ctx, edl, item, band, place, set(passed or ()), strict)
    if err:
        return err, ""
    return None, note + type_note


# ── the headline's measured type (band_type) ──────────────────────────────
# Diamandis run, Oct 2026: in 7 of 9 shorts the standing claim rendered
# SMALLER than the captions under it (a thin band, the kicker and its gap
# taking a third of it, headline.html shrinking the claim to fit, down to
# 28 px) and nothing said so before a reviewer did. The write measures the
# claim from the font files (band_type.headline_layout: the template's own
# layout pass), reports its cap height against the captions', refuses one
# smaller than them and names the card top, claim length or kicker that
# makes it legible. In the band it first takes what costs no design toward
# a claim that owns the band (HEADLINE_OWNS_RATIO): the kicker on its own
# line beside the corner mark (the mark covers the top-right only, so the
# band is the claim's) and a larger ``size`` — never a param the editor
# passed.
# The params whose change re-measures the claim strictly (an edit that
# leaves them alone is measured into a NOTE).
HEADLINE_TYPE_KEYS = frozenset(("text", "kicker", "kicker_y", "size", "width", "height",
                                "style", "accent_style", "y", "x", "align"))
# A claim under this many times the captions' cap height reads as the same
# size as them (reviewers flag "no bigger than the captions").
HEADLINE_OWNS_RATIO = band_type.OWNS_RATIO
# The picture-area floor the card advice is checked against (looks: a card
# covers at least 0.47 of the canvas under the brand slot; render_qc.
# PICTURE_FLOOR).
CARD_FLOOR = 0.47
# A kicker set beside the mark sits right above the claim: the claim's top
# within this of the strip's bottom.
KICKER_ASIDE_REACH = 0.035


def _caption_target(edl, W, H):
    """(cap height, label, captioned): the captions' cap height the claim is
    held to; a program with no caption track is held, advisory only, to a
    clean track's."""
    ref = band_type.caption_cap(edl, W, H)
    if ref:
        return ref[0], ref[1], True
    return band_type.NO_CAPTION_CAP, "a clean caption track (none here)", False


def _mark_strip(W, H):
    return band_type.mark_strip(W, H, top=feed_top(W, H))


def _solve_band_headline(p, W, H, target, passed):
    """The free moves toward a claim HEADLINE_OWNS_RATIO x the captions, for
    params the editor did not pass: the kicker beside the corner mark when
    it fits there, right above the claim, and the claim gains; then a
    larger size when the size caps the claim. (params, layout, moves)."""
    goal = target * HEADLINE_OWNS_RATIO
    lay = band_type.headline_layout(p, W, H)
    moves = []
    if lay["claim_cap"] >= goal - 1e-6:
        return p, lay, moves
    strip = _mark_strip(W, H)
    if lay["kicker_px"] and not lay["kicker_beside"] and "kicker_y" not in passed:
        ok, ky = band_type.kicker_beside_fits(p, W, H, strip)
        if ok:
            p2 = dict(p, kicker_y=ky)
            lay2 = band_type.headline_layout(p2, W, H)
            claim_top = _num_or(p2, "y", 0.0) - lay2["block_h"] / 2.0
            if lay2["claim_cap"] > lay["claim_cap"] * 1.02 \
                    and claim_top <= strip[3] + KICKER_ASIDE_REACH:
                p, lay = p2, lay2
                moves.append(f"kicker_y {ky:g} (the kicker on its own line beside the "
                             "corner mark; the band is the claim's)")
    if lay["claim_cap"] < goal - 1e-6 and lay["limit"] == "size" and "size" not in passed:
        now = _num_or(p, "size", 1.0)
        size = band_type.needed_size(p, W, H, goal) or band_type.SIZE_MAX
        lay2 = band_type.headline_layout(dict(p, size=size), W, H)
        if size > now + 1e-6 and lay2["claim_cap"] > lay["claim_cap"] * 1.01:
            # the band or the column may stop it short of that size: the
            # smallest size (in 0.01 steps) that sets the claim as large as
            # any up to it does, or at the goal
            steps = [round(now + 0.01 * k, 2)
                     for k in range(1, int(round((size - now) / 0.01)) + 1)]
            lays = [(sz, band_type.headline_layout(dict(p, size=sz), W, H)) for sz in steps]
            best = min(goal, max(ly["claim_cap"] for _sz, ly in lays))
            size, lay = next((sz, ly) for sz, ly in lays if ly["claim_cap"] >= best - 1e-6)
            p = dict(p, size=size)
            moves.append(f"size {size:g}")
    return p, lay, moves


def _lines(n):
    return f"{n} line{'s' if n != 1 else ''}"


def _type_line(lay, target, who, moves=()):
    ratio = lay["claim_cap"] / max(1e-6, target)
    ink = lay["ink"]
    line = (f"\nHEADLINE TYPE (measured from the font files): the claim's cap height is "
            f"{lay['claim_cap']:.3f} of the frame height ({lay['claim_px']:.0f} px type, "
            f"{_lines(lay['claim_lines'])}; its type draws x {ink[0]:.2f}-{ink[2]:.2f}, "
            f"y {ink[1]:.3f}-{ink[3]:.3f}) vs {who} {target:.3f}: {ratio:.2f}x.")
    if moves:
        line += " Set for it: " + "; ".join(moves) + "."
    return line


def _card_source_px(ctx, edl, s, e):
    """(w, h) source pixels of the source window the card live over program
    [s, e] shows, or None."""
    video = (getattr(ctx, "index", None) or {}).get("video") or {}
    if not video.get("width") or not video.get("height"):
        return None
    for cd in ((edl.get("effects") or {}).get("picture_cards") or []):
        try:
            a, b = float(cd["start"]), float(cd["end"])
            src = cd.get("source")
            if min(b, e) - max(a, s) < 0.5 * (e - s) or not isinstance(src, (list, tuple)) \
                    or len(src) != 4 or cd.get("panels"):
                continue
            return ((float(src[2]) - float(src[0])) * float(video["width"]),
                    (float(src[3]) - float(src[1])) * float(video["height"]))
        except (KeyError, TypeError, ValueError):
            continue
    return None


def headline_card(ctx, edl, item, band, target):
    """The largest card under the band a claim at ``target`` cap height
    needs: {top, band, card, fed}. ``card`` is band_type.largest_card
    against CARD_FLOOR; ``fed`` the largest this card's source window fills
    at 2x or less, when that is smaller (None otherwise). None when no band
    holds the claim at this size, or there is no band."""
    W, H = _canvas_size(ctx, edl)
    p = dict(item.get("params") or {})
    need = band_type.needed_band(p, W, H, target)
    if need is None or not band:
        return None
    # a band under HEADLINE_MIN_BAND is refused whatever it holds
    need = max(need, HEADLINE_MIN_BAND)
    card_top = round(band[0] + need + HEADLINE_GAP, 3)
    card = band_type.largest_card(card_top, W, H, floor=CARD_FLOOR)
    src = _card_source_px(ctx, edl, float(item["start"]), float(item["end"]))
    fed = band_type.largest_card(card_top, W, H, floor=CARD_FLOOR, src_px=src) if src else None
    if fed and fed["box"] == card["box"]:
        fed = None
    return {"top": card_top, "band": need, "card": card, "fed": fed}


def _card_room_note(ctx, edl, item, band):
    """A NOTE when the picture card live under the headline covers less than
    CARD_FLOOR of the frame and the band leaves room for a larger one: the
    largest card under this band (band_type.largest_card), '' otherwise."""
    if not band:
        return ""
    s, e = float(item["start"]), float(item["end"])
    import picture_cards
    area = None
    for cd in ((edl.get("effects") or {}).get("picture_cards") or []):
        try:
            if min(float(cd["end"]), e) - max(float(cd["start"]), s) < 0.5 * (e - s):
                continue
            area = sum((float(b[2]) - float(b[0])) * (float(b[3]) - float(b[1]))
                       for b in picture_cards.card_boxes(cd))
            break
        except (KeyError, TypeError, ValueError):
            continue
    if area is None or area >= CARD_FLOOR - 1e-6:
        return ""
    W, H = _canvas_size(ctx, edl)
    top = round(band[1] + HEADLINE_GAP, 3)
    card = band_type.largest_card(top, W, H, floor=CARD_FLOOR)
    if card["area"] < area + 0.02:
        return ""
    src = _card_source_px(ctx, edl, s, e)
    fed = band_type.largest_card(top, W, H, floor=CARD_FLOOR, src_px=src) if src else None
    return (f"\nNOTE (card): the picture card covers {area:.2f} of the frame, under the "
            f"{CARD_FLOOR:g} picture floor; under this band the largest card is {card['box']}, "
            f"area {card['area']:.2f} ({'meets' if card['meets_floor'] else 'also under'} it)"
            + (f"; its source window fills {fed['box']}, area {fed['area']:.2f}, at 2x or "
               "less" if fed and fed["box"] != card["box"] else "") + ".")


def _card_text(fit, band, with_=""):
    card, fed = fit["card"], fit["fed"]
    return (f"a card top at y {fit['top']:.3f} or lower (a band of {fit['band']:.3f} from y "
            f"{band[0]:.3f}; it is {band[1] - band[0]:.3f}){with_}: the largest card under it "
            f"is {card['box']}, area {card['area']:.2f}"
            + (" — meets" if card["meets_floor"] else " — UNDER")
            + f" the {CARD_FLOOR:g} picture floor"
            + (f" (this card's source window fills {fed['box']}, area {fed['area']:.2f}, at 2x "
               "or less)" if fed else ""))


def _headline_fix(ctx, edl, item, band=None, target=None, card_only=False):
    """The concrete ways to a claim at ``target`` (the captions' cap height),
    any one of: the card top (band height) that holds it, with the largest
    card left under that band against the picture floor; the claim length
    the present band holds; a kicker short enough to sit beside the corner
    mark, or none — each with the size it needs, and each only when it
    measures at ``target``. ``card_only``: the band itself is refused (under
    HEADLINE_MIN_BAND), so only a lower card fixes it. A list of phrases."""
    W, H = _canvas_size(ctx, edl)
    p = dict(item.get("params") or {})
    if target is None:
        target = _caption_target(edl, W, H)[0]
    size_now = _num_or(p, "size", 1.0)
    size_need = band_type.needed_size(p, W, H, target)
    if size_need is None:
        return [f"no band or size up to {band_type.SIZE_MAX:g} sets this style that large: "
                "another style, or a hook-tier word_slam for the hook"]
    sized = dict(p, size=max(size_now, size_need))
    kick = " ".join(str(p.get("kicker") or "").split())
    strip = _mark_strip(W, H)
    aside = band_type.headline_layout(p, W, H)["kicker_beside"]
    ok, ky = (band_type.kicker_beside_fits(sized, W, H, strip)
              if kick and not aside else (False, 0.0))
    if ok:
        sized["kicker_y"] = ky
    also = ([f"size {size_need:g}"] if size_need > size_now + 1e-6 else []) \
        + ([f"kicker_y {ky:g} (the kicker beside the corner mark)"] if ok else [])
    with_ = f", with {' and '.join(also)}" if also else ""
    with_size = f", with size {size_need:g}" if size_need > size_now + 1e-6 else ""
    fixes = []
    fit = headline_card(ctx, edl, dict(item, params=sized), band, target)
    if fit:
        fixes.append(_card_text(fit, band, with_))
    else:
        need = band_type.needed_band(sized, W, H, target)
        if need is not None:
            need = max(need, HEADLINE_MIN_BAND)
            fixes.append(f"height {need:.3f} or more (it is {_num_or(p, 'height', 0.15):.3f})"
                         f"{with_}")
    if card_only:
        return fixes
    chars = len(str(p.get("text") or "").replace("*", ""))
    n = band_type.max_claim_chars(sized, W, H, target)
    if 6 <= n < chars:
        fixes.append(f"a claim of about {n} characters or fewer (it has {chars}){with_}")
    if kick and not aside and not ok:
        # a shorter kicker is set beside the mark only where the claim then
        # sits right under it, and it fixes the claim only if the whole band
        # then sets it at the target
        k = band_type.kicker_chars_beside(sized, W, H, strip)
        lay_a = band_type.headline_layout(sized, W, H, kicker_beside=True)
        near = bool(strip) and (_num_or(sized, "y", 0.0) - lay_a["block_h"] / 2.0
                                <= strip[3] + KICKER_ASIDE_REACH)
        if k >= 6 and near and lay_a["claim_cap"] >= target - 1e-6:
            fixes.append(f"a kicker of at most about {k} characters (it has {len(kick)}), "
                         f"which sits beside the corner mark{with_size}")
        bare = dict(sized, kicker="")
        if band_type.headline_layout(bare, W, H)["claim_cap"] >= target - 1e-6:
            lay = band_type.headline_layout(sized, W, H)
            fixes.append(f"no kicker (it and its gap take {lay['block_h'] - lay['claim_h']:.3f} "
                         f"of the band; name the speaker in the claim){with_size}")
        elif 6 <= band_type.max_claim_chars(bare, W, H, target) < chars and n < 6:
            fixes.append(f"no kicker and a claim of about "
                         f"{band_type.max_claim_chars(bare, W, H, target)} characters or fewer"
                         f"{with_size}")
    return fixes


def _fix_text(fixes, lead="FIX, any one of"):
    if not fixes:
        return ""
    return f" {lead}: " + "; ".join(f"({k + 1}) {f}" for k, f in enumerate(fixes)) + "."


def _num_or(p, key, default):
    try:
        return float(p.get(key) if p.get(key) is not None else default)
    except (TypeError, ValueError):
        return default


def _kicker_clash(p, lay, W, H):
    """What a kicker set aside (kicker_y) runs onto — the free-tier mark's
    zone, the feed header, the claim — with the fix; '' when it is clear."""
    box = band_type.kicker_box(p, W, H, lay)
    if not box:
        return ""
    hits = []
    try:
        mark = keepout.watermark_zone(W, H)
        if box[0] < mark[2] and box[2] > mark[0] and box[1] < mark[3] and box[3] > mark[1]:
            hits.append(f"the free-tier mark's zone (x {mark[0]:.2f}-{mark[2]:.2f}, "
                        f"y {mark[1]:.3f}-{mark[3]:.3f})")
    except Exception:  # noqa: BLE001 — no mark geometry: the other checks
        pass
    if box[1] < feed_top(W, H) - 1e-3:
        hits.append(f"the feed header (above y {feed_top(W, H):.3f})")
    claim_top = _num_or(p, "y", 0.0) - lay["block_h"] / 2.0
    if box[3] > claim_top + 0.004:
        hits.append(f"the claim (its top at y {claim_top:.3f})")
    if not hits:
        return ""
    k = band_type.kicker_chars_beside(p, W, H, _mark_strip(W, H))
    return (f"the kicker set beside the corner mark (kicker_y {_num_or(p, 'kicker_y', 0):g}) "
            f"draws x {box[0]:.3f}-{box[2]:.3f}, y {box[1]:.3f}-{box[3]:.3f}, onto "
            f"{' and '.join(hits)}. "
            + (f"About {k} characters fit there; " if k >= 6 else "")
            + "kicker_y 0 sets it above the claim.")


def _headline_type(ctx, edl, item, band, place, passed, strict):
    """Measure the headline's claim against the captions: (error, note).
    Strict refuses a claim smaller than the captions (a program with none is
    only noted); otherwise the miss is a NOTE."""
    try:
        W, H = _canvas_size(ctx, edl)
        target, who, captioned = _caption_target(edl, W, H)
        p = dict(item.get("params") or {})
        y = _num_or(p, "y", 0.0)
        if band and not band[0] - 0.02 <= y <= band[1] + 0.02:
            band = None              # set off the band on purpose: no band advice
        if band and (place or strict):
            p, lay, moves = _solve_band_headline(p, W, H, target, passed)
            item["params"] = p
        else:
            lay, moves = band_type.headline_layout(p, W, H), []
        clash = _kicker_clash(p, lay, W, H)
        if clash and "kicker_y" not in passed and (place or strict):
            # the write's own kicker_y (an edit made the kicker longer):
            # back above the claim, and the claim is measured there
            p = dict(p, kicker_y=0.0)
            lay, clash = band_type.headline_layout(p, W, H), ""
            moves = moves + ["kicker_y 0 (the kicker no longer fits beside the corner mark: "
                             "back above the claim)"]
            item["params"] = p
    except Exception as exc:  # noqa: BLE001 — a measurement never blocks a write
        print(f"[motion] headline type skipped: {str(exc)[:160]}", flush=True)
        return None, ""
    strict = strict and captioned
    if clash and strict:
        return "REJECTED: " + clash, ""
    clash = f"\nNOTE (headline kicker): {clash}" if clash else ""
    line = _type_line(lay, target, who, moves)
    try:
        clash += _card_room_note(ctx, edl, item, band)
    except Exception as exc:  # noqa: BLE001 — advice
        print(f"[motion] card room skipped: {str(exc)[:160]}", flush=True)
    ratio = lay["claim_cap"] / max(1e-6, target)
    if ratio >= HEADLINE_OWNS_RATIO - 1e-6:
        return None, line + clash
    goal = target * (HEADLINE_OWNS_RATIO if ratio >= 1.0 - 1e-6 else 1.0)
    try:
        fixes = _headline_fix(ctx, edl, item, band, goal)
    except Exception as exc:  # noqa: BLE001 — the fix is advice
        print(f"[motion] headline fix skipped: {str(exc)[:160]}", flush=True)
        fixes = []
    if ratio >= 1.0 - 1e-6:
        return None, (line + f" Under {HEADLINE_OWNS_RATIO:g}x it reads as the captions' size, "
                      "not the hook." + _fix_text(fixes[:2], f"To {HEADLINE_OWNS_RATIO:g}x, any "
                                                  "one of") + clash)
    why = {"size": f"its size {_num_or(p, 'size', 1.0):g} caps it",
           "width": (f"its words fill the column in {_lines(lay['max_lines'])} at that "
                     "size")}.get(lay["limit"]) or (
        f"the band leaves it {lay['room']:.3f} of the frame height"
        + (" after the kicker and its gap" if lay["kicker_px"] and not lay["kicker_beside"]
           else ""))
    msg = (f"the headline's claim measures a cap height of {lay['claim_cap']:.3f} of the frame "
           f"height ({lay['claim_px']:.0f} px type, {_lines(lay['claim_lines'])}) — SMALLER "
           f"than {who} ({target:.3f}; {ratio:.2f}x): {why}. The hook must not be the "
           f"smallest type on screen.{_fix_text(fixes)}")
    if strict:
        return "REJECTED: " + msg, ""
    return None, f"\nNOTE (headline type): {msg}{clash}"


def _yield_report(ctx, edl, item):
    """One line on how a persistent item shares its band, from the stored
    footprints (what the renderer will do)."""
    try:
        W, H = _canvas_size(ctx, edl)
        items = motion_layer.program_items(edl, _program_duration(edl))
        live = next((m for m in items if m.get("id") == item.get("id")), None)
        if live is None:
            return ""
        shown, wins = motion_layer.headline_visible(live, items, W, H)
    except Exception as ex:  # noqa: BLE001 — a report never blocks the write
        print(f"[motion] headline report skipped: {str(ex)[:160]}", flush=True)
        return ""
    span = float(live["end"]) - float(live["start"])
    if not wins:
        return (f"\nYIELDS: nothing else occupies its band — it shows the whole "
                f"{span:.1f}s.")
    return (f"\nYIELDS: hands its band to the graphics over "
            + ", ".join(f"{a:.2f}-{b:.2f}s" for a, b in wins)
            + f" (swaps on the frame: gone as each lands, back over "
            f"{motion_layer.YIELD_IN_S:g}s from the frame it leaves; it holds every "
            f"gap of {motion_layer.YIELD_MERGE_S:g}s or more, so the band is never "
            f"empty) — on screen {shown:.1f}s of {span:.1f}s. Adding, moving or "
            "removing a lockup updates this at render time.")


def _band_note(ctx, edl, item):
    """For an ordinary graphic: which standing headline yields to it."""
    if motion_templates.persistent(item):
        return ""
    try:
        W, H = _canvas_size(ctx, edl)
        items = motion_layer.program_items(edl, _program_duration(edl))
        mine = next((m for m in items if m.get("id") == item.get("id")), None)
        if mine is None:
            return ""
        hits = []
        # it holds the band from its first ink (a phrase build's first row)
        lands = float(mine["start"]) + motion_layer._ink_lead(mine)
        for hl in items:
            if not motion_templates.persistent(hl):
                continue
            wins = motion_layer.yield_windows(hl, items, W, H)
            s0 = float(hl["start"]) - float(hl.get("phase_s") or 0.0)
            a1 = max(lands, float(hl["start"]))
            b1 = min(float(mine["end"]), float(hl["end"]))
            if b1 - a1 > 0.05 and any(a + s0 <= a1 + 1e-3 and b + s0 >= b1 - 1e-3
                                      for a, b in wins):
                hits.append(hl["id"])
    except Exception:  # noqa: BLE001
        return ""
    if not hits:
        return ""
    return (f"\nNOTE: headline {', '.join(hits)} yields its band to this graphic "
            "(fades out before it lands and back after it leaves).")


def _band_spill_note(ctx, edl, item, bbox=None):
    """For an ordinary graphic set in the free band above a picture card or a
    letterboxed picture (headline_band — the band the standing headline
    holds): a NOTE when it spills out of that band, down onto the top of the
    picture (a tall lockup touching the card) or up into the feed header. Advisory; '' otherwise. A box
    that is only the template's estimate (the browserless agent, MCP and
    shorts lanes) is that much less certain: it is named only past the
    estimate's own error (BAND_SPILL_EST_TOL), and the note says so."""
    if motion_templates.persistent(item) or item.get("layer") == "behind_subject":
        return ""
    try:
        W, H = _canvas_size(ctx, edl)
        fp = caption_carry.footprint_box(item, caption_carry.frame_ar(W, H))
        box = fp or bbox
        if not box:
            return ""
        est = bool(fp) and caption_carry.estimated(item)
        tol = BAND_SPILL_EST_TOL if est else BAND_SPILL_TOL
        video = (getattr(ctx, "index", None) or {}).get("video") or {}
        src = ((video["width"], video["height"])
               if video.get("width") and video.get("height") and not edl.get("canvas")
               else None)
        band = headline_band(edl, float(item["start"]), float(item["end"]), W, H, src=src)
        if not band:
            return ""
        top, bottom, what = band
        pic = bottom + HEADLINE_GAP
        y0, y1 = float(box[1]), float(box[3])
        if y0 >= pic - BAND_SPILL_MIN_IN:
            return ""                     # set on the picture, not in the band
        out = []
        if y1 > pic + tol:
            out.append(f"runs {y1 - pic:.3f} onto the top of {what} (y {pic:.3f})")
        if y0 < top - tol:
            out.append(f"rises into the feed header / the free-tier mark's zone "
                       f"(above y {top:.3f})")
        if not out:
            return ""
        draws = ("by its estimated box (no browser here; a preview measures it) it draws"
                 if est else "it draws")
        return (f"\nNOTE (band): {draws} y {y0:.3f}-{y1:.3f}, set in the band above {what} "
                f"(y {top:.3f}-{bottom:.3f}), and {' and '.join(out)}. Narrow it "
                "(width/size) or move its y so it sits inside the band.")
    except Exception as e:  # noqa: BLE001 — advice never blocks the write
        print(f"[motion] band check skipped: {str(e)[:160]}", flush=True)
        return ""


# A graphic counts as set in the band when it starts this far above the
# picture; it spills when it crosses the band's edges by more than this.
BAND_SPILL_MIN_IN = 0.02
BAND_SPILL_TOL = 0.004
# A browserless estimate (keepout.nominal_ink) misses a lockup's real edges by up to ~0.05 of the frame
# height either way (the showcase lockups: Jobs hook 0.033, paper 0.04,
# Thiel thesis 0.048, all too tall): only a spill past that is named, or
# every band lockup in a production lane would be told to shrink.
BAND_SPILL_EST_TOL = 0.05


# Sound is deliberate: templates declare sound ROLES (mapped onto the owner-
# approved real recordings in worker/sound_library), but nothing adds sound
# unless the editor asks for it on a moment that earns it.
SFX_DEFAULT = False


def _flag(v):
    """A boolean tool argument as a client sends it (True, 'true', 'false', 1)."""
    if isinstance(v, str):
        return v.strip().lower() in ("1", "true", "yes", "on")
    return bool(v)


def _hoist_face_flag(spec, params, allow):
    """(params, allow_face_overlap): the flag is an argument of the write,
    not a template param — one passed inside params (two editors did, Oct
    2026: "image_card has no parameter(s) ['allow_face_overlap']") is taken
    as the argument, and 'false' is false."""
    if isinstance(params, dict) and "allow_face_overlap" in params and \
            "allow_face_overlap" not in ((spec or {}).get("params") or {}):
        params = dict(params)
        inner = params.pop("allow_face_overlap")
        if allow is None:
            allow = inner
    return params, (None if allow is None else _flag(allow))


def _note_left_out(at, ctx, template, params):
    """Say which parameters a template does not have (validate leaves them
    out), so the model does not assume they drew."""
    try:
        known = motion_templates.spec(template).get("params") or {}
    except Exception:  # noqa: BLE001 - the tool words a bad template
        return
    extra = sorted(k for k in (params or {}) if k not in known) \
        if isinstance(params, dict) else []
    if extra and known:
        at.call_note(ctx, f"{template} has no {', '.join(extra)}: left out")


def add_motion_graphic(ctx, template, start, end=None, params=None, html=None,
                       layer=None, box=None, mute_captions=None, sfx=None,
                       id=None, purpose=None, allow_face_overlap=None):
    """Place a premium browser-rendered motion graphic on the program clock."""
    at = _at()
    template = str(template or "").strip()
    # A near template name and the caller's words in fields the template
    # lacks are carried onto what it has, and reported (p6460, #2159:
    # 'chapter' and chapter_title {text, eyebrow} were both refused).
    template, resolved = motion_templates.resolve(template)
    if resolved:
        at.call_note(ctx, resolved)
    if isinstance(params, str):
        try:
            params = json.loads(params) if params.strip() else {}
        except ValueError:
            return "REJECTED: params must be a JSON object."
    params, carried = motion_templates.adapt_params(template, params)
    if carried:
        at.call_note(ctx, f"{template}: carried {', '.join(carried)}")
    _note_left_out(at, ctx, template, params)
    try:
        spec = motion_templates.spec(template)
    except ValueError as e:
        return f"REJECTED: {e}"
    params, allow_face_overlap = _hoist_face_flag(spec, params, allow_face_overlap)
    resolved = []
    try:
        motion_templates.check_params(template, params or {}, html=html,
                                      notes=resolved)
    except ValueError as e:
        return f"REJECTED: {e}"
    for note in resolved:
        at.call_note(ctx, note)
    edl = json.loads(json.dumps(ctx.latest_edl()["json"]))
    # one type system: an accent (ink, font role) the editor did not pass
    # comes from the short's Look, never from the template's own default
    look_fill = {}
    try:
        look_fill = motion_look.look_defaults(edl, template, spec, params or {})
    except Exception as e:  # noqa: BLE001 — the Look never blocks a write
        print(f"[motion] look defaults skipped: {str(e)[:160]}", flush=True)
    try:
        clean = motion_templates.check_params(template, dict(look_fill, **(params or {})),
                                              html=html)
    except ValueError:
        look_fill = {}
        clean = motion_templates.check_params(template, params or {}, html=html)
    prog = _program_duration(edl)
    if prog <= 0.3:
        return "REJECTED: there is no program yet — place footage first, then add motion graphics."
    persistent = motion_templates.persistent(template)
    try:
        s = float(start)
        e = float(end) if end is not None else (
            prog if persistent else s + float(spec.get("duration") or 3.0))
    except (TypeError, ValueError):
        return "REJECTED: start/end must be program seconds (numbers)."
    req = (s, e)
    s = round(min(max(s, 0.0), max(0.0, prog - 0.2)), 3)
    e = round(min(max(e, s + 0.2), prog), 3)
    items = [dict(m) for m in (edl.get("motion") or [])]
    if id is not None:
        if not _ID_RE.match(str(id)):
            return "REJECTED: id must be 1-40 letters, digits, '_' or '-'."
        if any(m.get("id") == id for m in items):
            # The same id again is a change to that graphic: 56 calls were
            # told to say it with the other verb.
            at.call_note(ctx, f"{id} already placed: changed in place")
            return set_motion_graphic(
                ctx, id, start=start, end=end, params=params, html=html,
                layer=layer, box=box, mute_captions=mute_captions, sfx=sfx,
                template=template, purpose=purpose,
                allow_face_overlap=allow_face_overlap)
        mid = str(id)
    else:
        mid = at._next_item_id(items, "mg")
    hero = _tier(clean) == "hero"
    hero_y = hero and "y" not in (params or {})
    layer = layer or ("behind_subject" if hero else None) or spec.get("layer") or "above_captions"
    if layer not in LAYERS:
        return f"REJECTED: layer must be one of {', '.join(LAYERS)}."
    hero_note = ""
    if hero and layer != "behind_subject":
        # the hero tier is a word BEHIND the speaker; above the picture it
        # would be a word up to 30% of the frame height over the face
        clean, hero, hero_y = dict(clean, tier="display"), False, False
        hero_note = _HERO_OFF_NOTE.format(layer=layer)
    item = {"id": mid, "template": template, "start": s, "end": e, "params": clean,
            "layer": layer}
    if template == "html":
        item["html"] = html
    box_note = ""
    if box is not None:
        box, box_note = _box_in_fractions(ctx, edl, box)
        item["box"] = box
    if mute_captions is not None:
        item["mute_captions"] = bool(mute_captions)
    if purpose:
        item["purpose"] = " ".join(str(purpose).split())[:300]
    if allow_face_overlap:
        item["allow_face_overlap"] = True
    clamp = ""
    if abs(req[0] - s) > 0.05 or abs(req[1] - e) > 0.05:
        clamp = f"\nCLAMPED: requested {req[0]:g}-{req[1]:g}s into this {prog:g}s program; placed at {s}-{e}s."
    band_note = ""
    if persistent:
        err, band_note = _persistent_contract(
            ctx, edl, item, items, place="y" not in (params or {}),
            passed=(params or {}).keys())
        if err:
            return err
        if sfx:
            band_note += "\nNOTE: a persistent headline is silent; sfx ignored."
            sfx = False
        if s <= HEADLINE_OPENS_S and "entrance" not in (params or {}):
            item["params"] = dict(item["params"], entrance="none")
            band_note += ("\nHEADLINE: it opens the program, so it is on screen complete "
                          "from frame 0 (the thumbnail; no fade-in). Pass entrance to "
                          "animate it in.")
    if hero_y:
        # a hero word sits at head height (the head crosses its letters)
        item["params"] = dict(item["params"], y=_hero_y(ctx, edl, item))
    # a number completes on its spoken word (may move the window or set 'land');
    # a lockup's reading is timed on the window as it lands; a word-timed
    # window starts on its first visible word and an edge near a cut snaps
    _landed, number_note = _number_landing(ctx, edl, item, prog)
    size_note = _cap_size_levels(item)
    _attach_reading(ctx, edl, item)
    window_note = (_cover_at_open(item) + _on_first_word(ctx, edl, item)
                   + _snap_to_cuts(ctx, edl, item, prog))
    s, e = item["start"], item["end"]
    fit_note = _hero_fit(ctx, edl, item) if hero else ""
    series_before = _attach_series(edl, items + [item])
    err, where, bbox, rep = _probe_full(ctx, edl, item)
    if err:
        return err
    keep_note, moved_where = _keep_out(ctx, edl, item, rep)
    where = moved_where or where
    behind_note = ""
    if layer == "behind_subject":
        behind_note, err = _attach_subject_matte(ctx, edl, item, bbox)
        if err:
            if not hero:
                return err
            # the hero tier's safe fallback: no usable matte here, so the
            # word is drawn above the picture at the display tier and kept
            # clear of the face like any slam
            err, where, behind_note = _hero_fallback(ctx, edl, item, err)
            if err:
                return err
            layer = item["layer"]
        elif hero:
            _store_hero_front(ctx, edl, item)
            hero_note += fit_note
    items.append(item)
    edl["motion"] = items
    series_note = _series_refresh(edl, item, series_before)
    notes = []
    cues = _sfx_cues(spec, clean, s, e, seed=mid, with_dur=True) if (SFX_DEFAULT if sfx is None else sfx) else []
    if cues:
        notes += _apply_owned_sfx(ctx, edl, mid, cues)
    sound = (f"; sound cues hitting at: {', '.join(f'{c[1]}@{c[0]:g}s' for c in cues)}" if cues else "")
    depth = " BEHIND the subject" if layer == "behind_subject" else ""
    res = ctx.write_edl(edl, f"motion graphic {template}{depth} at {s}-{e}s [{mid}]{sound}")
    if res.startswith("REJECTED"):
        return res
    tail = (_yield_report(ctx, edl, item) if persistent
            else _band_note(ctx, edl, item) + _band_spill_note(ctx, edl, item, bbox))
    return (res + where + box_note + band_note + keep_note + clamp + number_note + size_note
            + window_note + series_note + hero_note
            + (f"\nNOTE: {'; '.join(notes)}" if notes else "")
            + _owned_sfx_checks(ctx, edl, mid)
            + behind_note + tail + _caption_integrity_notes(ctx, edl, item)
            + _look_notes(ctx, edl, item, look_fill))


def _owned_sfx_checks(ctx, edl, mid):
    """The placement CHECK lines for a graphic's own sound cues ('' when it
    has none): agent_tools._sfx_check_lines over mg_<mid>_sfxN."""
    ids = [s.get("id") for s in edl.get("sfx") or []
           if str(s.get("id", "")).startswith(_owned_sfx_prefix(mid))]
    if not ids:
        return ""
    return "".join("\n" + c for c in _at()._sfx_check_lines(ctx, edl, ids))


def set_motion_graphic(ctx, id, start=None, end=None, params=None, html=None,
                       layer=None, box=None, mute_captions=None, sfx=None,
                       template=None, purpose=None, allow_face_overlap=None):
    """Patch one motion graphic in place (params merge; owned sounds follow)."""
    edl = json.loads(json.dumps(ctx.latest_edl()["json"]))
    items = [dict(m) for m in (edl.get("motion") or [])]
    hit = next((m for m in items if m.get("id") == id), None)
    if not hit:
        have = ", ".join(m.get("id", "?") for m in items) or "none"
        return f"REJECTED: no motion graphic '{id}'. Existing: {have}."
    old_start, old_end = float(hit["start"]), float(hit["end"])
    old_shape = json.dumps([hit.get(k) for k in
                            ("start", "end", "template", "params", "html", "box", "layer")],
                           sort_keys=True)
    if template is not None and template == hit.get("template"):
        # REAL_USER_BRUTE (31 Oct): naming the graphic's OWN template is not
        # a template change. It used to reset every param ("hook_title needs
        # 'text'") and a trial user's "make the opening title a little
        # bigger" (production project 5270) never reached the edit.
        template = None
    if template is not None:
        try:
            motion_templates.spec(template)
        except ValueError as e:
            return f"REJECTED: {e}"
        hit["template"] = template
    if isinstance(params, str):
        try:
            params = json.loads(params) if params.strip() else {}
        except ValueError:
            return "REJECTED: params must be a JSON object."
    try:
        params, allow_face_overlap = _hoist_face_flag(
            motion_templates.spec(hit["template"]), params, allow_face_overlap)
    except ValueError:
        pass
    # replace_params is apply_edit_batch's upsert switch (72627d0b), and
    # editors pass it here inside params: 'phrase_build has no parameter(s)
    # ['replace_params']' (2 refusals on 23-24 Oct, last job 104970). True
    # replaces the whole set, as there; false is this tool's own merge.
    params, size_note_in = _relative_size(hit, params)
    replace = False
    if isinstance(params, dict) and "replace_params" in params:
        params = dict(params)
        replace = bool(params.pop("replace_params"))
    merged = dict(hit.get("params") or {}) if template is None and not replace \
        else {}
    merged.update(params or {})
    if html is not None:
        hit["html"] = html
    resolved = []
    try:
        hit["params"] = motion_templates.check_params(hit["template"], merged,
                                                      html=hit.get("html"),
                                                      notes=resolved)
    except ValueError as e:
        return f"REJECTED: {e}"
    for note in resolved:
        _at().call_note(ctx, note)
    wrong_way = _size_direction_refusal(hit, json.loads(old_shape)[3] or {}, purpose)
    if wrong_way:
        return wrong_way
    size_moved = template is None and _record_base_size(
        hit, json.loads(old_shape)[3] or {}, params)
    if size_moved:
        _record_face_band(ctx, edl, hit)
    same = _same_params_note(hit, json.loads(old_shape)[3] or {}, params)
    if same and template is None and html is None and start is None and end is None \
            and layer is None and box is None and mute_captions is None:
        return same
    prog = _program_duration(edl)
    try:
        if start is not None:
            hit["start"] = round(min(max(float(start), 0.0), max(0.0, prog - 0.2)), 3)
        if end is not None:
            hit["end"] = round(min(max(float(end), hit["start"] + 0.2), prog), 3)
    except (TypeError, ValueError):
        return "REJECTED: start/end must be numbers."
    if hit["end"] <= hit["start"] + 0.2:
        hit["end"] = round(min(prog, hit["start"] + 0.2), 3)
    if layer is not None:
        if layer not in LAYERS:
            return f"REJECTED: layer must be one of {', '.join(LAYERS)}."
        hit["layer"] = layer
    elif _tier(hit["params"]) == "hero" and _tier(json.loads(old_shape)[3]) != "hero":
        # a word made the hero sits behind the speaker by default (falls
        # back above the picture when no matte can be measured), at head
        # height unless a y is passed
        hit["layer"] = "behind_subject"
        if "y" not in (params or {}):
            hit["params"] = dict(hit["params"], y=_hero_y(ctx, edl, hit))
    hero_note = ""
    if _tier(hit["params"]) == "hero" and hit.get("layer") != "behind_subject":
        # the hero tier is a word BEHIND the speaker (see add_motion_graphic)
        hit["params"] = dict(hit["params"], tier="display")
        hero_note = _HERO_OFF_NOTE.format(layer=hit.get("layer") or "above_captions")
    box_note = ""
    if box is not None:
        box, box_note = _box_in_fractions(ctx, edl, box)
        hit["box"] = box or None
    if mute_captions is not None:
        hit["mute_captions"] = bool(mute_captions)
    if purpose is not None:
        hit["purpose"] = " ".join(str(purpose).split())[:300] or None
    if allow_face_overlap is not None:
        if allow_face_overlap:
            hit["allow_face_overlap"] = True
        else:
            hit.pop("allow_face_overlap", None)
    if hit["template"] != "html":
        hit.pop("html", None)
    persistent = motion_templates.persistent(hit)
    band_note = ""
    if persistent:
        became = template is not None and not motion_templates.persistent(
            json.loads(old_shape)[2] or "")
        err, band_note = _persistent_contract(
            ctx, edl, hit, items, place=became and "y" not in (params or {}),
            passed=(params or {}).keys(),
            strict=became or bool(set(params or {}) & HEADLINE_TYPE_KEYS))
        if err:
            return err
        if sfx:
            band_note += "\nNOTE: a persistent headline is silent; sfx ignored."
            sfx = False
    # a number completes on its spoken word (may move the window or set 'land');
    # a lockup's reading is timed on the window as it lands; a word-timed
    # window starts on its first visible word and an edge near a cut snaps
    old_land = (hit.get("params") or {}).get("land")
    _landed, number_note = _number_landing(ctx, edl, hit, prog)
    relanded = (hit.get("params") or {}).get("land") != old_land
    size_note = _cap_size_levels(hit)
    _attach_reading(ctx, edl, hit)
    window_note = (_cover_at_open(hit) + _on_first_word(ctx, edl, hit)
                   + _snap_to_cuts(ctx, edl, hit, prog))
    fit_note = (_hero_fit(ctx, edl, hit)
                if _tier(hit["params"]) == "hero" and hit.get("layer") == "behind_subject" else "")
    series_before = _attach_series(edl, items)
    err, where, bbox, rep = _probe_full(ctx, edl, hit)
    if err:
        return err
    probed_params = json.dumps(hit.get("params"), sort_keys=True)
    keep_note, moved_where = _keep_out(ctx, edl, hit, rep)
    where = moved_where or where
    behind_note = ""
    if hit.get("layer") == "behind_subject":
        shape = json.dumps([hit.get(k) for k in
                            ("start", "end", "template", "params", "html", "box", "layer")],
                           sort_keys=True)
        stale = ((hit.get("behind") or {}).get("geom")
                 not in (None, subject_matte_geom(edl.get("frame"))))
        if not hit.get("behind") or shape != old_shape or stale:
            # A new window needs a new mask (it is pixels of that footage);
            # a new design re-measures how much of it the subject crosses
            # (a cache hit when the window is unchanged); a mask measured in
            # a framing set_frame has since replaced is measured again.
            behind_note, err = _attach_subject_matte(ctx, edl, hit, bbox)
            if err:
                if _tier(hit.get("params")) != "hero":
                    return err
                # a hero word whose new window has no usable matte: the
                # safe fallback (above the picture, display tier, face-safe)
                err, where, behind_note = _hero_fallback(ctx, edl, hit, err)
                if err:
                    return err
            elif _tier(hit.get("params")) == "hero":
                _store_hero_front(ctx, edl, hit)
        elif _tier(hit.get("params")) == "hero" \
                and not (hit.get("behind") or {}).get("fallback"):
            _store_hero_front(ctx, edl, hit)
        if hit.get("layer") == "behind_subject":
            hero_note += fit_note
    else:
        hit.pop("behind", None)
    type_note = ""
    if size_moved:
        type_note = _type_size_note(
            ctx, edl, hit, json.loads(old_shape)[3] or {},
            rep if json.dumps(hit.get("params"), sort_keys=True) == probed_params else None)
    edl["motion"] = items
    series_note = _series_refresh(edl, hit, series_before)
    owned = [s for s in (edl.get("sfx") or []) if str(s.get("id", "")).startswith(_owned_sfx_prefix(id))]
    notes = []
    tspec = motion_templates.spec(hit["template"])
    # A new length moves the cues that follow it (a ``land`` landing, an
    # end-relative or fitted cue): those are re-derived rather than shifted.
    span, old_span = hit["end"] - hit["start"], old_end - old_start
    respaced = (bool(owned) and abs(span - old_span) > 1e-6
                and _sfx_cues(tspec, hit["params"], 0.0, span, seed=id, with_dur=True)
                != _sfx_cues(tspec, hit["params"], 0.0, old_span, seed=id, with_dur=True))
    checked = False
    if sfx is True or (sfx is None and owned and (template is not None or params or respaced or relanded)):
        cues = _sfx_cues(tspec, hit["params"], hit["start"], hit["end"], seed=id, with_dur=True)
        notes += _apply_owned_sfx(ctx, edl, id, cues)
        checked = True
    elif sfx is False:
        edl["sfx"] = [s for s in (edl.get("sfx") or []) if s not in owned]
    elif owned and abs(hit["start"] - old_start) > 1e-6:
        d = hit["start"] - old_start
        for s in edl.get("sfx") or []:
            if s in owned:
                sound_library.retime(s, sound_library.hit_at(s) + d)
    res = ctx.write_edl(edl, f"updated motion graphic {id} ({hit['template']}) at {hit['start']}-{hit['end']}s")
    if res.startswith("REJECTED"):
        return res
    tail = (_yield_report(ctx, edl, hit) if persistent
            else _band_note(ctx, edl, hit) + _band_spill_note(ctx, edl, hit, bbox))
    return (res + size_note_in + type_note + where + box_note + band_note + keep_note + number_note + size_note
            + window_note + series_note + hero_note
            + (f"\nNOTE: {'; '.join(notes)}" if notes else "")
            + (_owned_sfx_checks(ctx, edl, id) if checked else "")
            + (behind_note or "") + tail + _caption_integrity_notes(ctx, edl, hit)
            + _look_notes(ctx, edl, hit, {}))


def _record_base_size(hit, old_params, passed):
    """WAVE_A (31 Oct): a template that reads ``base_size`` (hook_title) lays
    its lines out at that size and scales the type by size / base_size, so
    a size change on a title whose widest line already fills the column
    grows the type (re-breaking into more lines) instead of rendering
    pixel-identical. The first size change records the size the title was
    laid out at; later ones keep it. True when the size moved."""
    try:
        spec = motion_templates.spec(hit["template"]).get("params") or {}
    except ValueError:
        return False
    if "base_size" not in spec or "size" not in spec:
        return False
    params = hit.get("params") or {}
    default = float(spec["size"].get("default", 1.0))
    try:
        was = float(old_params.get("size", default))
        now = float(params.get("size", default))
    except (TypeError, ValueError):
        return False
    if abs(now - was) < 1e-6:
        return False
    if not float(old_params.get("base_size") or 0) and \
            "base_size" not in (passed if isinstance(passed, dict) else {}):
        hit["params"] = dict(params, base_size=was)
    return True


def _record_face_band(ctx, edl, hit):
    """The band a grown title may fill (band_top/band_bottom), clear of the
    face over its window: below the face for a title under it, above it for
    one over it; the frame's safe band when no face is measured. Leaves the
    params untouched when the template has no band or nothing is known."""
    try:
        spec = motion_templates.spec(hit["template"]).get("params") or {}
    except ValueError:
        return
    if "band_top" not in spec or "band_bottom" not in spec:
        return
    params = hit.get("params") or {}
    if not float(params.get("base_size") or 0):
        return
    W, H = _canvas_size(ctx, edl)
    lo, hi = (0.08, 0.86) if H > W else (0.06, 0.92)
    y = float(params.get("y", 0.42))
    zones = []
    try:
        if getattr(ctx, "has_main_video", True):
            track = keepout.face_track(edl, getattr(ctx, "index", None) or {}, W, H,
                                       float(hit["start"]), float(hit["end"]),
                                       measure=_face_measure(ctx))
            zones = keepout.zones_of(track)
    except Exception as ex:  # noqa: BLE001 — the frame's safe band answers
        print(f"[motion] face band skipped: {str(ex)[:160]}", flush=True)
        zones = []
    if zones and not hit.get("allow_face_overlap"):
        fy0 = min(float(z[1]) for z in zones)
        fy1 = max(float(z[3]) for z in zones)
        if y >= (fy0 + fy1) / 2.0:
            lo = max(lo, fy1 + 0.02)
        else:
            hi = min(hi, fy0 - 0.02)
    if hi - lo < 0.05:
        return
    hit["params"] = dict(params, band_top=round(lo, 3), band_bottom=round(hi, 3))


def _type_px(ctx, edl, item, rep=None):
    """(type px, lines, measured) the title draws at: the template's own
    measurement when a browser probes here (motion_engine.probe 'info'),
    else hook_fit's estimate (the agent image ships no Chromium)."""
    import hook_fit
    W, H = _canvas_size(ctx, edl)
    if rep is None:
        try:
            rep = _probe_item(item, W, H)
        except Exception:  # noqa: BLE001 — the estimate below answers
            rep = None
    info = rep.get("info") if isinstance(rep, dict) else None
    if isinstance(info, dict) and info.get("type_px"):
        return float(info["type_px"]), int(info.get("lines") or 0), True
    est = hook_fit.estimate(item.get("params") or {}, W, H)
    if not est:
        return None
    return float(est["type_px"]), int(est["lines"]), False


def _type_size_note(ctx, edl, hit, old_params, rep):
    """What a size change did to the PICTURE (WAVE_A, 31 Oct: 1.3 -> 1.5
    rendered pixel-identical and the reply said "bigger"). Records the
    turn's first and latest type size on ctx (trial_reply reads it)."""
    try:
        before = _type_px(ctx, edl, dict(hit, params=dict(old_params)))
        after = _type_px(ctx, edl, hit, rep)
    except Exception as ex:  # noqa: BLE001 — a measurement never blocks an edit
        print(f"[motion] type size skipped: {str(ex)[:160]}", flush=True)
        return ""
    if not before or not after or before[0] <= 0:
        return ""
    try:
        seen = getattr(ctx, "title_type_px", None)
        if not isinstance(seen, dict):
            seen = {}
            ctx.title_type_px = seen
        row = seen.setdefault(hit["id"], {"before": before[0]})
        row["after"] = after[0]
    except Exception:  # noqa: BLE001
        pass
    g = after[0] / before[0]
    pct = int(round(abs(g - 1.0) * 100))
    lines = (f", now on {after[1]} lines (was {before[1]})"
             if after[1] and before[1] and after[1] != before[1] else "")
    if g >= 1.04:
        return f"\nRENDERED: the title's type draws about {pct}% bigger than before{lines}."
    if g <= 0.96:
        return f"\nRENDERED: the title's type draws about {pct}% smaller than before{lines}."
    try:
        up = float(hit["params"].get("size", 1)) > float(old_params.get("size", 1))
    except (TypeError, ValueError):
        up = True
    return ("\nRENDERED: NO VISIBLE CHANGE: " + hit["id"] + " draws exactly as before: "
            + ("its widest word already fills the frame's width and the safe band leaves no room "
               "for more lines. Do not tell the user it is bigger; say it is already as large as "
               "it fits, and offer fewer words or a separate line for the key word."
               if up else "the type stays the size it was. Do not tell the user it is smaller."))


_SIZE_WORDS = {"xs": 0.75, "s": 0.87, "small": 0.87, "smaller": 0.87, "m": 1.0, "medium": 1.0,
               "l": 1.15, "large": 1.15, "bigger": 1.15, "larger": 1.15, "xl": 1.3, "xxl": 1.45}


def _relative_size(hit, params):
    """(params, note): REAL_USER_BRUTE (31 Oct). For "make the opening title
    a little bigger" the Claude lanes passed {"scale": 1.25}, then
    {"size": "xl"}, both refused, then {"size": 1.25}: SMALLER than the
    title's 1.3. A template whose size is a number reads 'scale' (when it
    has no 'scale' of its own) as a multiplier of the current size, and a
    size word (s/m/l/xl, bigger) as a step from it."""
    if not isinstance(params, dict) or not params:
        return params, ""
    try:
        spec = motion_templates.spec(hit["template"]).get("params") or {}
    except ValueError:
        return params, ""
    p = spec.get("size") or {}
    if p.get("type") not in ("float", "int"):
        return params, ""
    try:
        cur = float((hit.get("params") or {}).get("size", p.get("default", 1.0)))
    except (TypeError, ValueError):
        return params, ""
    factor = None
    out = dict(params)
    if "scale" in out and "scale" not in spec and "size" not in out:
        try:
            factor = float(out.pop("scale"))
        except (TypeError, ValueError):
            return params, ""
    elif isinstance(out.get("size"), str):
        word = out["size"].strip().lower()
        try:
            float(word)
        except ValueError:
            factor = _SIZE_WORDS.get(word)
            if factor is None:
                return params, ""
    if factor is None or factor <= 0:
        return params, ""
    lo, hi = p.get("min"), p.get("max")
    new = cur * factor
    if lo is not None:
        new = max(float(lo), new)
    if hi is not None:
        new = min(float(hi), new)
    out["size"] = round(new, 3)
    return out, (f"\nNOTE: read as relative to the current size: size {cur:g} x {factor:g} -> "
                 f"{out['size']:g} (absolute, range {lo:g}-{hi:g}).")


_BIGGER = re.compile(r"(?i)\b(bigger|larger|enlarg\w*|increas\w*|grow|scale (?:it )?up|more prominent|"
                     r"stand out more|bolder)\b")
_SMALLER = re.compile(r"(?i)\b(smaller|reduc\w*|shrink\w*|decreas\w*|scale (?:it )?down|less prominent|"
                      r"tone (?:it )?down)\b")


def _size_direction_refusal(hit, old_params, purpose):
    """REAL_USER_BRUTE (31 Oct): "make the opening title a little bigger"
    came out SMALLER (size 1.3 -> 1.25): the model read 'size' as a
    multiplier. A size change against the direction its own purpose states
    is refused with the current value, so the retry lands."""
    text = str(purpose or "")
    up, down = bool(_BIGGER.search(text)), bool(_SMALLER.search(text))
    if up == down:
        return None
    try:
        p = (motion_templates.spec(hit["template"]).get("params") or {}).get("size") or {}
    except ValueError:
        return None
    if p.get("type") not in ("float", "int"):
        return None
    try:
        was = float(old_params.get("size", p.get("default", 1.0)))
        now = float((hit.get("params") or {}).get("size", was))
    except (TypeError, ValueError):
        return None
    if (up and now < was) or (down and now > was):
        lo, hi = p.get("min"), p.get("max")
        step = round(min(hi, was * 1.15), 2) if up and hi is not None else round(max(lo or 0, was * 0.85), 2)
        return (f"REJECTED: 'size' is the absolute size, not a multiplier: {hit['id']} is at "
                f"size {was:g} now (range {lo:g}-{hi:g}), so size {now:g} makes it "
                f"{'SMALLER' if up else 'BIGGER'}, against the purpose. For '{'bigger' if up else 'smaller'}' "
                f"pass a value {'above' if up else 'below'} {was:g}, e.g. size {step:g}.")
    return None


def _same_params_note(hit, old_params, passed):
    """A params patch that leaves every value as it was (the value it already
    has, or one past the template's range that clamps back to it): say what
    the values ARE and their range, so a relative ask ("a little bigger")
    can pick a value that changes something. None when anything changed."""
    if not isinstance(passed, dict) or not passed or hit.get("params") != old_params:
        return None
    try:
        spec = motion_templates.spec(hit["template"]).get("params") or {}
    except ValueError:
        spec = {}
    parts = []
    for k, asked in passed.items():
        p = spec.get(k) or {}
        now = old_params.get(k, p.get("default"))
        rng = (f" (range {p['min']:g}-{p['max']:g})"
               if isinstance(p.get("min"), (int, float)) and isinstance(p.get("max"), (int, float)) else "")
        edge = ""
        if isinstance(p.get("max"), (int, float)) and isinstance(now, (int, float)) and now >= p["max"]:
            edge = " — already the largest it goes"
        elif isinstance(p.get("min"), (int, float)) and isinstance(now, (int, float)) and now <= p["min"]:
            edge = " — already the smallest it goes"
        parts.append(f"{k} is {now!r}{rng}{edge} (you passed {asked!r})")
    return (f"NO CHANGE: {hit['id']} ({hit['template']}) already has these values: "
            + "; ".join(parts) + ". For a relative ask (bigger, smaller, higher) pass a value "
            "that differs from the current one, inside the range; at the end of a range say "
            "so plainly instead of claiming a change.")


def remove_motion_graphic(ctx, id):
    edl = json.loads(json.dumps(ctx.latest_edl()["json"]))
    items = [m for m in (edl.get("motion") or []) if m.get("id") != id]
    if len(items) == len(edl.get("motion") or []):
        have = ", ".join(m.get("id", "?") for m in edl.get("motion") or []) or "none"
        return f"REJECTED: no motion graphic '{id}'. Existing: {have}."
    edl["motion"] = items
    # the run it belonged to is re-derived: a sibling's size follows its
    # series, so a changed one is measured again
    _series_refresh(edl, {"id": id}, {m.get("id"): json.dumps(m.get("series"), sort_keys=True)
                                      for m in items if isinstance(m, dict)})
    edl["sfx"] = [s for s in (edl.get("sfx") or []) if not str(s.get("id", "")).startswith(_owned_sfx_prefix(id))]
    return ctx.write_edl(edl, f"removed motion graphic {id} and its sound cues")


_TEMPLATE_PARAM = {"type": "string", "description": "Template name from list_motion_templates, or 'html'."}
_PARAMS_PARAM = {"type": "object", "description": "Template parameters (see list_motion_templates)."}
_ALLOW_FACE_PARAM = {"type": "boolean", "description": (
    "Keep a deliberate placement over the face (skips the keep-out move).")}
_MUTE_PARAM = {"type": "boolean", "description": (
    "Omit (default): captions drop the words it shows; every other heard word stays "
    "captioned beside it. true = the same (no graphic mutes a whole window: every heard "
    "word reaches the screen once), muting only where no band is clear of it; false = "
    "captions keep running (a shown number/*starred* word is still not repeated).")}

TOOL_SPECS = {
    "list_motion_templates": (
        list_motion_templates,
        "READ: the premium motion-graphics library (animated titles, captions-adjacent type, "
        "counters, callouts, lists, social/UI cards, charts, transitions, textures, CTAs) with "
        "each template's purpose, params and built-in sound cues. Call once before designing "
        "motion beats.",
        {"category": {"type": "string", "description": "Optional filter: type, data, callout, social, "
                      "layout, transition, texture, cta, caption."},
         "template": {"type": "string"}}),
    "add_motion_graphic": (
        add_motion_graphic,
        "Place a browser-rendered, After-Effects-grade motion graphic on the PROGRAM clock: "
        "spring/blur entrances, glow, gradients, 3D depth, masks, icon/emoji pops, counters, "
        "UI cards. One call = a finished composition, silent by default; pass sfx=true only for a "
        "moment that earns sound (its template cues map to the approved sound library and are "
        "levelled against the voice at their landings; CHECK lines flag a bright cue on a payoff "
        "word's onset or more than 1-2 sounds in a talking short). start/end are program seconds; end defaults to the "
        "template's natural duration. Cue it to the exact word/beat it amplifies (use word "
        "times from get_kept_transcript). layer='above_captions' (default for designed moments) "
        "or 'below_captions'. layer='behind_subject' is the premium depth signature: the "
        "graphic (a giant hero word, a number, a shape) is drawn INTO the shot and the "
        "speaker stays in FRONT of it — the person is measured out of the footage like "
        "add_text_behind (same rules: one continuous take, no speed ramp, >=0.4s; refused "
        "with the measured reason when there is no clear subject), and the reply reports how "
        "much of the graphic the subject crosses. Use it for 1-2 hero moments per short, with "
        "BIG type placed where the speaker's head/shoulders cross it. CAPTIONS: leave "
        "mute_captions unset — the captions drop exactly the spoken words this graphic shows "
        "(its number, slammed word, quoted kicker or rows) and keep every other spoken word "
        "(every heard word reaches the screen once — a lockup's rows no longer get micro "
        "bridge lines: the words they leave out are captioned beside it), moved to a band "
        "clear of the box it draws, the face and any card layout while it is up; the reply "
        "NOTEs the words captioned beside it and the words it must mute because no band is "
        "clear (then carry them on it, e.g. as a kicker, or move it off the caption band). "
        "mute_captions=true no longer hides a whole window; false keeps them all running (a "
        "number or *starred* word it shows is still not repeated). template='html' takes your own HTML/CSS/JS on the "
        "MG runtime in `html`. Every label must remain readable: use MG.minType(element) "
        "or MG.fitSecondary for secondary type (cap height >=2.2% of canvas height), "
        "then reflow the composition to fit; never hide words or shrink footnotes to decoration. "
        "The write is rejected if the composition errors or draws nothing. "
        "HEADLINE BAND: template='headline' is PERSISTENT — the standing claim headline of a "
        "card or letterbox layout, one per program (end omitted = the program end; y omitted = "
        "centred in the free band above the card or picture). It yields its band on its own at "
        "render time (fades out before any graphic in the band lands, back after it leaves), never "
        "mutes captions and is silent; the reply lists the windows it yields. "
        "FACE KEEP-OUT: the write measures where the graphic draws against the speaker's face "
        "and mouth over its window (through the crop, zooms and cards) and the 9:16 safe area "
        "(6% side margins, the right 12% clear between y 0.5 and 0.85, nothing below y 0.80); a "
        "graphic that covers the face or leaves the safe area is MOVED to the nearest clear zone "
        "with its own y (and x/align/side where it has them) — above the head, below the chin, "
        "beside the face — and the reply says what moved (KEEP-OUT) or why nothing fits (NOTE). "
        "allow_face_overlap=true keeps a deliberate design over the face. NUMBERS land on "
        "their word: a counter completes 20 ms before its spoken number's onset in the "
        "transcript (the write sets its `land`; a count really counts, 0 -> value over ~0.4 s "
        "into the word, its window opening 0.45 s before it so it never runs across the setup; "
        "a 'reveal' starts on the word; a spoken range is value '30–40', each figure landing "
        "on its own word) and a word_slam whose hero is a figure ('32%', '$1.2B'; "
        "not a name like 'GPT-4') moves onto it — the reply says NUMBER LANDED, and NOTEs a "
        "moved window that now overlaps a neighbour. "
        "THE WINDOW: a word-timed graphic (phrase_build, marker_text over a spoken line) "
        "starts on its first visible word (WINDOW), and an entrance or exit within 0.15 s of "
        "a cut moves onto the cut frame so the change is one event (CUT-SNAP; never more than "
        "0.15 s off its word; a number's entrance stays on its number). ONE TYPE SYSTEM: an "
        "accent/color you do not pass comes from the short's Look (the captions' highlight "
        "colour, else the accent its graphics wear; LOOK in the reply), and the reply NOTEs "
        "(look) a second accent, a fourth type role or broadcast furniture in an editorial "
        "Look, with the fix. phrase_build sets only its rows (at most 4, at most 3 sizes: "
        "SIZES); back-to-back slams of one style are a SERIES sharing one size per line. "
        "TIERS (word_slam tier, optional): 'hook' is the opening title as a headline (main "
        "line at 7%+ of the frame height, lead-in small above it) that owns its zone: the "
        "captions wait until it exits (HOOK; mute_captions=false keeps them); "
        "'payoff' locks a number and its noun up in the "
        "accent ('*140* / characters') — the short's largest lockup (NOTE (payoff) names a "
        "taller one); 'hero' is ONE giant word per short, behind the speaker by default on a "
        "measured person matte, drawn as a face-safe display slam above the picture when no "
        "person matte can be had (HERO FALLBACK). "
        "THE COVER (one call): template='cover_headline', start=0, end ~2.5-3, params "
        "{text: a strong curiosity title, 3-10 words, *stars* for the accent} sets the "
        "short's opening frame as a thumbnail: huge centred condensed caps, complete on frame "
        "0, then it fades into the talk; it owns its zone like the hook tier (the captions "
        "wait until it exits; COVER). For SOME shorts, never every one.",
        {"template": _TEMPLATE_PARAM, "start": {"type": "number"}, "end": {"type": "number"},
         "params": _PARAMS_PARAM, "html": {"type": "string"},
         "layer": {"type": "string", "enum": list(LAYERS)},
         "box": {"type": "array", "items": {"type": "number"}, "minItems": 4, "maxItems": 4,
                 "description": "Optional capture region hint [x0,y0,x1,y1] frame fractions."},
         "mute_captions": _MUTE_PARAM, "sfx": {"type": "boolean"},
         "id": {"type": "string"}, "purpose": {"type": "string"},
         "allow_face_overlap": _ALLOW_FACE_PARAM}),
    "set_motion_graphic": (
        set_motion_graphic,
        "Patch an existing motion graphic by id — window, params (merged into the current ones), "
        "template, layer, html or caption muting (mute_captions as in add_motion_graphic; the "
        "drawn box captions keep clear of is re-measured). Its owned sound cues move with it; sfx=true "
        "re-derives them, sfx=false removes them. A behind_subject graphic whose window "
        "changes is re-measured against its new footage. Every patch re-runs the face and "
        "safe-area keep-out (see add_motion_graphic): a y that would cover the face is moved "
        "and reported; allow_face_overlap=true keeps it (false clears that). A number "
        "graphic is re-landed on its spoken number like add_motion_graphic; the window, "
        "cut-snap, size, series, tier and Look checks re-run too (a word made tier='hero' "
        "goes behind the speaker unless layer is passed). Modify instead of removing and "
        "re-adding.",
        {"id": {"type": "string"}, "start": {"type": "number"}, "end": {"type": "number"},
         "params": _PARAMS_PARAM, "html": {"type": "string"}, "template": {"type": "string"},
         "layer": {"type": "string", "enum": list(LAYERS)},
         "box": {"type": "array", "items": {"type": "number"}},
         "mute_captions": _MUTE_PARAM, "sfx": {"type": "boolean"},
         "purpose": {"type": "string"}, "allow_face_overlap": _ALLOW_FACE_PARAM}),
    "remove_motion_graphic": (
        remove_motion_graphic,
        "Remove one motion graphic by id together with its owned sound cues.",
        {"id": {"type": "string"}}),
    "list_sound_library": (
        list_sound_library,
        "READ: Valmera's sound library — real recordings approved by ear (whooshes, swish, impact, "
        "risers, camera shutters, keyboard typing, clicks, pop, tick, ding, glitches, cash register, "
        "heartbeat) with when to use each and its measured hit level. Place with "
        "add_sfx(storage_key='sound:<id>', at=<the frame it hits>), gain_db unset so it is "
        "levelled against the voice. Sound only on meaningful on-screen moments with a visual "
        "partner: zero by default in a podcast short, at most 1-2 (≈ one every 4-5 s at most "
        "elsewhere), never on captions, never a pun on the spoken word.",
        {"role": {"type": "string", "description": "optional role filter, e.g. whoosh, click, riser"}}),
}
