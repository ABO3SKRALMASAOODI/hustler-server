"""Build a new program from a named pool of indexed uploads."""
import bisect
import math
import os

from schemas import canvas_edl
from timeline import Timeline


def candidates(ctx, asset, idx, hint):
    """Rank real source moments. The editor supplies the subject match by sight."""
    import cv2
    import comparison_evidence
    from agent_tools import _comparison_sample_times

    duration = float(asset.get("duration_s") or (idx.get("video") or {}).get("duration") or 0)
    if asset["kind"] == "image_ref":
        return [(1., 0., 0., math.inf)]
    shots = [(float(s["start"]), float(s["end"])) for s in idx.get("shots") or []]
    shots = shots or [(0., duration)]
    if duration <= 0:
        duration = max(e for _, e in shots)
    times = _comparison_sample_times(idx, duration, 6)
    if hint is not None:
        times = [float(hint)] + times
    frames = comparison_evidence.indexed_frames(idx, times, os.path.join(ctx.workdir, "upload_assembly"))
    samples = (idx.get("spatial") or {}).get("samples") or []
    motion = (idx.get("motion") or {}).get("sections") or []
    evidence = {t: path for t, path, _ in frames or []}
    out = []
    for t in sorted(set(times) | evidence.keys()):
        a, b = next(((a,b) for a,b in shots if a <= t <= b), (0.,duration))
        spatial = min(samples, key=lambda s: abs(s["t"]-t)) if samples else {}
        section = next((s for s in motion if s["start_s"] <= t <= s["end_s"]), {})
        picture = cv2.imread(evidence[t], cv2.IMREAD_GRAYSCALE) if t in evidence else None
        sharp = (min(1., cv2.Laplacian(picture, cv2.CV_32F).var()/160.)
                 if picture is not None else min(1., spatial.get("edge_density", 0.)*4))
        score = (sharp + .25*bool(spatial.get("faces")) -
                 .5*float(section.get("blank_share",0)) - .3*float(section.get("freeze_share",0)))
        if hint is not None:
            score += 3. / (1. + abs(t - float(hint)))
        out.append((score, t, max(0.,a), min(duration,b)))
    return sorted(out, reverse=True)


def sequence(sources, target, cadence, beats):
    count = max(len(sources), round(target / cadence))
    step = target / count
    cuts = [0.]
    for i in range(1, count):
        aim = step*i
        pos = bisect.bisect_left(beats, aim)
        near = min(beats[max(0,pos-1):pos+1], key=lambda b: abs(b-aim), default=aim)
        cuts.append(round(near if abs(near-aim) < step*.42 else aim, 2))
    cuts.append(target)
    items, used = [], {}
    clock = 0.
    for end in cuts[1:]:
        # Short measured shots give their spare time to the following
        # upload; the last slot can take several shots to finish on time.
        while clock < end-.004:
            asset, pool = sources[len(items) % len(sources)]
            key = asset["storage_key"]
            previous = used.setdefault(key, [])
            want = round(end-clock, 2)
            def rank(row):
                score,t,a,b = row
                reuse = any(left <= t <= right for left,right in previous)
                return (min(1., (b-a)/want), score - 2.*reuse)
            _, t, a, b = max(pool, key=rank)
            duration = min(want, math.floor((b-a)*100)/100 if math.isfinite(b) else want)
            if duration < .05:
                # Never create a sub-frame scene at a grid rounding edge.
                break
            start = max(a,min(b-duration,t-duration/2))
            item = dict(id=f"ins{len(items)+1}", asset_key=key, at_output_s=clock,
                        kind="image" if asset["kind"]=="image_ref" else "video",
                        duration_s=duration, fit="pad_blur")
            if item["kind"] == "video":
                item["source_start_s"] = round(start,3)
            items.append(item)
            previous.append((start,start+duration))
            clock = round(clock+duration,2)
    return items


def assemble_uploads(ctx, sources, target_s, shot_s=3., ratio=None):
    import agent_tools
    import db
    from tools_ext.punctuation_tools import _music_moments
    try:
        target, cadence = round(float(target_s),2), float(shot_s)
        if not all(math.isfinite(v) and v >= .2 for v in (target,cadence)):
            raise ValueError("target_s and shot_s must each cover a visible shot")
        pool = []
        seen = set()
        for spec in sources:
            key = spec["asset_key"]
            if key in seen:
                continue
            seen.add(key)
            asset, err = agent_tools._resolve_media_asset(ctx,key,("original","video_clip","image_ref"))
            if err:
                return err
            idx = (ctx.index if asset["kind"]=="original" else
                   (ctx.db.run(db.get_index_by_sha,asset["sha256"]) or {}).get("json")
                   if asset.get("sha256") else {}) or {}
            windows = [w for w in candidates(ctx,asset,idx,spec.get("subject_at_s")) if w[3]-w[2]>=.05]
            if not windows:
                return f"No measurable footage is available in {key}."
            pool.append((asset,windows))
    except (TypeError, ValueError, KeyError) as exc:
        return f"Could not read the assembly inputs: {exc}"
    if not pool:
        return "Name the uploads to assemble."
    old = ctx.latest_edl()["json"]
    edl = canvas_edl(ratio or getattr(ctx,"canvas_ratio","16:9"))
    if not ratio and old.get("canvas"):
        edl["canvas"] = old["canvas"]
    previous_length = Timeline(old.get("keep") or [], old.get("inserts") or [],
                               old.get("speed") or []).out_duration
    for item in old.get("music") or []:
        if (item.get("start") or 0) >= target:
            continue
        end = item.get("end")
        fills_program = end is None or abs(end - previous_length) < .05
        edl["music"].append(dict(item, end=target if fills_program else min(end, target)))
    timeline = Timeline([[0,target]])
    music, _ = _music_moments(ctx, edl, timeline, "beat")
    items = sequence(pool,target,cadence,sorted(t for t,_,_ in music or []))
    edl["inserts"] = items
    keys = {item["asset_key"] for item in items}
    clock = "on the soundtrack's measured beat grid" if music else "at the specified pace"
    return ctx.write_edl(edl, f"built {len(items)} shots from {len(keys)} of {len(pool)} uploads "
                         f"{clock} ({sum(s['duration_s'] for s in items):.2f}s)")
