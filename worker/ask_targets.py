"""Measured targets for an open ask's own write: where on the current film it still has work.

An open ask keeps driving its own write until it is met. The note that sends the editor back to it
names measured places, never a bare "do it again": for a cut ask, the idle stretches of the upload
(activity.segment, the measurement find_activity reports) that the film still keeps; for a zoom or a
sound-effect ask, the film's measured event peaks that carry no camera move or sound yet. p5756
(gate R2): the job ended after repair pass 4 with "remove boring moments", zooms and "entertaining
cuts" open, idle walking left at 131, 428 and 627 s and two zooms aimed at nothing.

Signal processing only: what the customer asked is read by the ledger's model (its write_tool and
devices fields); this module measures the film.
"""

# The writes whose ask is met by cutting the programme (asks.CUT_WRITES has the same set).
CUT_WRITES = frozenset({"keep_segments", "cut_range", "cut_output_range", "cut_silences",
                        "remove_filler_words", "restore_range"})
DEAD_AIR_WRITES = frozenset({"cut_silences", "remove_filler_words"})
ZOOM_WRITES = frozenset({"add_zoom", "add_zoom_path", "punch_in_on_emphasis"})
SFX_WRITES = frozenset({"add_sfx", "add_web_sfx", "fetch_sfx", "audition_sfx_candidates",
                        "search_sfx"})
LIMIT = 8


def _clock(edl):
    import timeline
    return timeline.Timeline(edl.get("keep") or [], edl.get("inserts") or [], edl.get("speed") or [])


def _track(ctx):
    """The upload's measured activity, only when already measured (never a long measure here)."""
    try:
        import agent_tools
        track, _why = agent_tools._activity_track(ctx, cached_only=True)
        return track
    except Exception:  # noqa: BLE001 - no measurement: the note says how to get one
        return None


def idle_in_film(track, edl, min_s=3.0, limit=LIMIT):
    """[(src_start, src_end, out_start, out_end)]: the upload's idle stretches the film still keeps,
    longest first, each at least min_s long."""
    import activity
    seg = activity.segment(track)
    tl = _clock(edl)
    keep = [(float(a), float(b)) for a, b in edl.get("keep") or [] if b is not None and a is not None]
    rows = []
    for a, b, _mean in seg.get("idle") or []:
        for ka, kb in keep:
            lo, hi = max(float(a), ka), min(float(b), kb)
            if hi - lo < min_s:
                continue
            o0, o1 = tl.src_to_out(lo), tl.src_to_out(hi)
            if o0 is None or o1 is None:
                continue
            rows.append((round(lo, 2), round(hi, 2), round(o0, 2), round(o1, 2)))
    rows.sort(key=lambda r: -(r[1] - r[0]))
    return rows[:limit]


def _taken(edl, lane):
    """Film seconds already carrying a camera move (lane zoom) or a sound effect (lane sfx)."""
    if lane == "sfx":
        out = []
        for s in edl.get("sfx") or []:
            try:
                out.append((float(s.get("at")), float(s.get("at"))))
            except (TypeError, ValueError):
                continue
        return out
    fx = edl.get("effects") if isinstance(edl.get("effects"), dict) else {}
    out = []
    for z in list(fx.get("zooms") or []) + list(fx.get("zoom_paths") or []):
        try:
            out.append((float(z.get("start")), float(z.get("end"))))
        except (TypeError, ValueError):
            continue
    return out


def peaks_in_film(track, edl, lane, gap=2.5, limit=LIMIT):
    """[(film second, strength)]: the strongest measured event peaks of the upload that the film keeps
    and that carry nothing of this lane yet (no camera move, or no sound effect, within gap seconds)."""
    import activity
    import numpy as np
    s, fps, _used = activity.score(track)
    seg = activity.segment(track)
    tl = _clock(edl)
    taken = _taken(edl, lane)
    found = []
    for a, b, _pk, _mn in seg.get("active") or []:
        i0, i1 = int(float(a) * fps), int(float(b) * fps)
        if i1 <= i0 or i0 >= len(s):
            continue
        j = i0 + int(np.argmax(s[i0:min(i1, len(s))]))
        out = tl.src_to_out(j / fps)
        if out is None:
            continue
        if any(t0 - gap <= out <= t1 + gap for t0, t1 in taken):
            continue
        found.append((round(float(out), 2), round(float(s[j]), 2)))
    found.sort(key=lambda r: -r[1])
    picked = []
    for t, v in found:
        if all(abs(t - p) >= gap for p, _ in picked):
            picked.append((t, v))
        if len(picked) >= limit:
            break
    return sorted(picked)


def lanes(ask):
    """Which measured targets an ask's own write takes, from the ledger model's fields."""
    tool = (ask or {}).get("write_tool")
    devices = set((ask or {}).get("devices") or [])
    out = []
    if tool in DEAD_AIR_WRITES:
        # A silence or filler ask is met on measured dead air (still picture, quiet sound), never on
        # a quiet-looking stretch the sound still carries (p5717, gate R3: told to cut the idle
        # stretches, the editor cut 16 s out of a music video whose "pauses" were the song).
        out.append("dead_air")
    elif tool in CUT_WRITES or ((ask or {}).get("kind") == "film" and (ask or {}).get("cut") == "new"):
        out.append("cut")
    if tool in ZOOM_WRITES or "zoom" in devices:
        out.append("zoom")
    if tool in SFX_WRITES or "sfx" in devices:
        out.append("sfx")
    return out


def dead_air_in_film(ctx, edl, min_s=0.5, limit=LIMIT):
    """[(src_start, src_end, out_start, out_end)]: speech gaps the film still plays that measure as dead
    air (agent_tools' liveness: still picture and quiet sound). A gap the picture or the sound carries
    is the film playing and is never a target."""
    import agent_tools
    from timeline import Timeline
    gaps, basis = agent_tools._dead_air(ctx, min_s)
    if basis != "speech" or not gaps:
        return []
    agent_tools._read_liveness(ctx, gaps, measure=True)
    tl = Timeline(edl.get("keep") or [], edl.get("inserts") or [], edl.get("speed") or [])
    out = []
    for g in gaps:
        if g.get("live") is not False:
            continue
        for a, b in tl.span_to_out(float(g["start"]), float(g["end"])):
            if b - a >= min_s:
                out.append((round(float(g["start"]), 2), round(float(g["end"]), 2), round(a, 2), round(b, 2)))
    return out[:limit]


def dead_air_note(ctx, edl):
    """The measured dead air for a silence ask, or the plain fact that there is none. Never raises."""
    try:
        rows = dead_air_in_film(ctx, edl)
    except Exception as exc:  # noqa: BLE001 - a measurement fault leaves the plain dispatch
        print(f"[asks] dead air unavailable: {type(exc).__name__}: {str(exc)[:120]}", flush=True)
        return ""
    if not rows:
        return ("Measured dead air in the film: none. Every pause plays picture or sound, so the "
                "silences are already cut: change nothing for this ask and say so with that measurement.")
    return ("Dead air the film still plays (still picture, quiet sound; source seconds for cut_range, film "
            "time in brackets): " + ", ".join(f"{a:g}-{b:g} s [film {o0:g}-{o1:g} s]" for a, b, o0, o1 in rows)
            + ". Cut those, and nothing the picture or the sound carries.")


def note(ctx, ask, edl, track=None):
    """One line of measured targets for this ask's write, or "" when it has none. track: the measured
    activity, None to read it here, False when it is known to be unmeasured. Never raises."""
    kinds = lanes(ask)
    if not kinds or not getattr(ctx, "has_main_video", True):
        return ""
    if kinds == ["dead_air"]:
        return dead_air_note(ctx, edl)
    if track is None:
        track = _track(ctx)
    if not track:
        return ("Run find_activity for the measured idle stretches and event peaks of the film, "
                "then write at those places.")
    bits = []
    try:
        if "cut" in kinds:
            idle = idle_in_film(track, edl)
            if idle:
                bits.append("Idle stretches the film still keeps (cut_range takes the source seconds; "
                            "film time in brackets): " + ", ".join(
                                f"{a:g}-{b:g} s [film {o0:g}-{o1:g} s, {b - a:.0f} s]" for a, b, o0, o1 in idle)
                            + ". Cut them, keeping any length the customer gave.")
        if "zoom" in kinds:
            peaks = peaks_in_film(track, edl, "zoom")
            if peaks:
                bits.append("Event peaks with no camera move yet (film seconds for add_zoom, aimed at the "
                            "action there): " + ", ".join(f"{t:g} s" for t, _v in peaks) + ".")
        if "sfx" in kinds:
            peaks = peaks_in_film(track, edl, "sfx")
            if peaks:
                bits.append("Event peaks with no sound effect yet (film seconds for add_sfx at=, each "
                            "sound matched to what happens there): " + ", ".join(f"{t:g} s" for t, _v in peaks) + ".")
    except Exception as exc:  # noqa: BLE001 - a measurement fault leaves the plain dispatch
        print(f"[asks] targets unavailable: {type(exc).__name__}: {str(exc)[:120]}", flush=True)
        return ""
    return " ".join(bits)
