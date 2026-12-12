"""Department ``direction``: measured activity over the main video (P0 #60).

  find_activity   where the picture moves and sharp sounds hit, over every
                  frame (activity.py), as active / idle stretches and a keep
                  list: "cut the space between serves" on a 45-minute match
                  cuts the dead time instead of asking for timestamps.

Model-free signal processing; the implementation lives in agent_tools
(find_activity), which shares the proxy, heartbeat and storage helpers.
"""

DEPARTMENT = "direction"


def find_activity(ctx, **kwargs):
    import agent_tools
    return agent_tools.find_activity(ctx, **kwargs)


TOOL_SPECS = {
    "find_activity": (
        find_activity,
        "READ: MEASURED activity of the main video: where the picture moves "
        "and sharp sounds hit, over every frame at 4 samples a second (not "
        "sampled stills), as active and idle SOURCE stretches with a ready "
        "keep list. Use it on long footage when the user asks to cut dead "
        "time, the space between plays, serves, points, reps or takes, or "
        "anything where nothing is happening (sports, games, workouts, "
        "wordless footage). Verify a few stretch starts with ONE batched "
        "look_at, then keep_segments. Never ask the user for timestamps "
        "this tool can measure. sensitivity 0-1 (0.5 = this take's own "
        "split; higher finds quieter activity); min_idle_s joins activity "
        "across shorter lulls.",
        {"start": {"type": "number"}, "end": {"type": "number"},
         "min_active_s": {"type": "number"},
         "min_idle_s": {"type": "number"},
         "sensitivity": {"type": "number", "minimum": 0, "maximum": 1},
         "pad_before_s": {"type": "number"},
         "pad_after_s": {"type": "number"}}),
}

COMPACT = {
    "find_activity": (
        "Measured motion + sound-hit activity over every frame: active/idle "
        "SOURCE stretches and a keep list, to cut dead time between plays."),
}


# ------------------------------------------------------------ #2947 p6751
def match_reference_shots(ctx, reference, start=0.0, end=None):
    """Each shot of an uploaded reference edit, located in the main video by
    picture match (picture_match.py), in the reference's order."""
    import hashlib
    import json
    import os
    import uuid

    import activity
    import agent_tools
    import picture_match
    import storage

    asset, err = agent_tools._resolve_media_asset(ctx, reference, ("video_clip",))
    if err:
        return err
    try:
        ref_path = agent_tools._asset_local_path(ctx, asset)
        proxy = ctx.proxy_path()
    except Exception as exc:  # noqa: BLE001
        return (f"TRANSIENT_FAILURE: the files could not be read right now "
                f"({str(exc)[:140]}); call match_reference_shots again.")
    ref_dur = float(agent_tools._asset_media_duration(ctx, asset) or 0.0)
    dur = agent_tools._activity_source_duration(ctx)
    if dur <= 0:
        dur = float(picture_match._probe_duration(proxy) or 0.0)
    lo = max(0.0, float(start or 0.0))
    hi = dur if end is None else min(dur, float(end))
    want = activity.chunks_for(dur, lo, hi)
    pkey = agent_tools._proxy_key(ctx)
    base = (f"analysis/picsig/v{picture_match.SIG_VERSION}/"
            f"{hashlib.sha1(pkey.encode('utf-8')).hexdigest()}") if pkey else None
    have = dict(_SIG_WINDOWS.get(base) or {}) if base else {}

    def _wkey(i):
        return f"{base}.c{int(activity.CHUNK_S)}.{i}.npz"

    for i in want:
        if i in have or not base:
            continue
        local = os.path.join(ctx.workdir, f"picsig_{i}_{uuid.uuid4().hex[:6]}.npz")
        try:
            if storage.exists(_wkey(i)):
                storage.download_to(_wkey(i), local, check_capacity=False)
                with open(local, "rb") as fh:
                    got = picture_match.from_bytes(fh.read())
                if got["version"] == picture_match.SIG_VERSION:
                    have[i] = got
        except Exception as exc:  # noqa: BLE001 - measured again below
            print(f"[picsig] window {i} unreadable: {str(exc)[:120]}", flush=True)
        finally:
            if os.path.exists(local):
                os.remove(local)

    def _keep(i, window):
        have[i] = window
        if base:
            _SIG_WINDOWS.setdefault(base, {})[i] = window
            path = os.path.join(ctx.workdir, f"picsig_{i}.npz")
            with open(path, "wb") as fh:
                fh.write(picture_match.to_bytes(window))
            try:
                storage.upload_file(path, _wkey(i), "application/octet-stream")
            finally:
                os.remove(path)

    missing = [i for i in want if i not in have]
    if missing:
        workers = max(1, min(activity.CHUNK_WORKERS, (os.cpu_count() or 2) // 2))
        activity.measure_chunks(
            proxy, dur, missing, agent_tools.ACTIVITY_TOOL_BUDGET_S,
            workers=workers, on_chunk=_keep,
            progress=lambda _t: agent_tools._touch_job_heartbeat(ctx),
            measure_fn=picture_match.measure_window)
    searched = [i for i in want if i in have]
    if not searched:
        return ("TRANSIENT_FAILURE: the source's picture signature did not finish in this "
                "call; every finished part is kept, so call match_reference_shots again with "
                "the same arguments and it continues.")
    frames, times = picture_match.join(have, searched)
    keep_t = (times >= lo) & (times <= hi)
    frames, times = frames[keep_t], times[keep_t]
    shots = picture_match.reference_shots(ref_path, ref_dur)
    refs = picture_match._reference_frames(ref_path, shots)
    rows = picture_match.match(frames, times, refs, shots,
                               ref_aspect=picture_match._probe_aspect(ref_path),
                               src_aspect=picture_match._probe_aspect(proxy))
    agent_tools._metric(ctx, "reference_matches")
    lines, keep = [], []
    for k, row in enumerate(rows, start=1):
        a, b = row["ref"]
        if not row["source"]:
            lines.append(f"{k}. ref {a:.2f}-{b:.2f}s: no usable picture to match (a flat or "
                         "black frame); look at it with look_at_asset")
            continue
        s, e = row["source"]
        ok = picture_match.confident(row)
        lines.append(
            f"{k}. ref {a:.2f}-{b:.2f}s ({b - a:.2f}s) -> source {agent_tools._fmt_t(s)}-"
            f"{agent_tools._fmt_t(e)} [{s:.2f}, {e:.2f}] score {row['score']:.2f}, next best "
            f"elsewhere {row['runner_up'] if row['runner_up'] is not None else '-'}"
            + ("" if ok else " WEAK: check this one with look_at at the source time"))
        keep.append([s, e])
    n_ok = sum(1 for r in rows if picture_match.confident(r))
    part = ""
    if len(searched) < len(want):
        upto = min(hi, (searched[-1] + 1) * activity.CHUNK_S)
        part = (f"\nSEARCHED SO FAR: {lo:.0f}-{upto:.0f}s of {lo:.0f}-{hi:.0f}s (every finished "
                "part is kept). A WEAK shot may sit in the part not searched yet: call "
                "match_reference_shots again with the same arguments to search the rest.")
    return agent_tools._cap(
        f"REFERENCE SHOTS of '{os.path.basename(str(reference))}' ({ref_dur:.1f}s, {len(rows)} "
        f"shots) located in the main video by picture match over every {1 / picture_match.SIG_FPS:g}s "
        f"of the source (grey and edge correlation, crop and grade tolerant; a measurement, "
        f"not a model's guess): {n_ok} of {len(rows)} measured matches.\n" + "\n".join(lines)
        + part
        + f"\nKEEP LIST IN THE REFERENCE'S ORDER (each shot its reference length, "
          f"{sum(e - s for s, e in keep):.1f}s in all): {json.dumps([[round(s, 2), round(e, 2)] for s, e in keep])}"
        + "\nTo recreate it: keep_segments(segments=<that list>, play_as_listed=true) plays them "
          "in this order; set the reference's frame (set_frame) and use the reference's own "
          "soundtrack as the bed (extract_audio on the reference, then add_music) so the cuts "
          "land where the reference cuts. Check WEAK shots with ONE batched look_at before "
          "placing them.")


_SIG_WINDOWS = {}

TOOL_SPECS["match_reference_shots"] = (
    match_reference_shots,
    "READ: find each shot of an uploaded REFERENCE edit (a fan edit, a trailer, an "
    "example cut) in the long main video by PICTURE MATCH over the whole source, not "
    "sampled stills: returns, in the reference's order, the source range of every shot "
    "with its length, a measured score and the next-best place, and a keep list that "
    "recreates the reference shot for shot. Tolerates the reference's crop (9:16 from a "
    "wide film), zoom, grade and centred text. Use it whenever the customer asks to "
    "recreate, copy or match an uploaded edit from their footage, before saying a scene "
    "is not in the source. reference: the uploaded clip's storage key.",
    {"reference": {"type": "string"},
     "start": {"type": "number"}, "end": {"type": "number"}},
)
REQUIRED_ARGS = {"match_reference_shots": ["reference"]}
COMPACT["match_reference_shots"] = (
    "Find each shot of an uploaded reference edit in the long main video by picture "
    "match: source ranges in the reference's order, scores, a keep list.")
