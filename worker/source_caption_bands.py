"""Place new captions outside measured source subtitles until their repaint takes effect."""
import caption_place
import db


def _source(ctx):
    return ctx.db.run(db.latest_asset, ctx.project_id, "original") or {}


def remember(ctx, regions, *, complete):
    bands = [{k: r[k] for k in ("x", "y", "w", "h", "first_s", "last_s")}
             for r in regions if r.get("kind") == "captions" and "first_s" in r]
    if not bands:
        return
    ctx.source_caption_bands = bands
    if not complete or not hasattr(ctx, "db"):
        return
    source = _source(ctx)
    if source and (source.get("meta") or {}).get("source_caption_bands") != bands:
        ctx.db.run(db.update_asset_meta, source["id"], {"source_caption_bands": bands})


def placement(ctx, edl, cfg):
    import agent_tools as tools
    from score.asks import output_size
    track = cfg.get("placement_track") or []
    bands = getattr(ctx, "source_caption_bands", None)
    if bands is None and hasattr(ctx, "db"):
        bands = (_source(ctx).get("meta") or {}).get("source_caption_bands")
    if not bands or not edl.get("keep"):
        return track
    repairs = list((edl.get("source_clean") or {}).get("regions") or [])
    for patch in edl.get("patches") or []:
        repairs.extend(patch.get("regions") or [])
    boundaries = {float(t) for span in edl["keep"] for t in span}
    for rows, keys in ((bands, ("first_s", "last_s")), (track, ("t0", "t1")),
                       (repairs, ("start", "end"))):
        boundaries.update(r[k] for r in rows for k in keys if r.get(k) is not None)
    edges = sorted(boundaries)
    style = cfg.get("style") or {}
    size = output_size(edl, getattr(ctx, "index", {}))
    if not size:
        return track
    width, height = size
    margin = caption_place.line_height(dict(edl, captions=cfg), width, height) * 1.5
    output, changed = [], False
    for a, b in zip(edges, edges[1:]):
        mid = (a + b) / 2
        if not any(s <= mid < e for s, e in edl["keep"]):
            continue
        previous = next((row for row in track if row["t0"] <= mid < row["t1"]), None)
        position = (previous or {}).get("position") or style.get("position") or "bottom"
        anchor = (previous or {}).get("anchor_y") or style.get("anchor_y") or tools._caption_anchor_for(position, (0., 1.))
        occupied = []
        for r in bands:
            if not r["first_s"] <= mid <= r["last_s"]:
                continue
            if any((patch.get("start") or 0) <= mid and (patch.get("end") is None or patch["end"] > mid)
                   and tools._rect_cover(patch, r) >= .98 for patch in repairs):
                continue
            box = (r["x"], r["y"], r["x"] + r["w"], r["y"] + r["h"])
            visible = tools._source_box_to_output(ctx, edl, mid, box)
            if visible:
                occupied.append(visible)
        row = None
        if any(z[0] < .85 and z[2] > .15 and z[1] - margin <= anchor <= z[3] + margin for z in occupied):
            free = caption_place.free_bands(occupied, (.05, .95), (.15, .85))
            available = [max(lo + margin, min(anchor, hi - margin)) for lo, hi in free if hi-lo >= 2*margin]
            if available:
                row = {"position": position, "anchor_y": round(min(available, key=lambda y: abs(y-anchor)), 4),
                       "reason": "clear of measured source subtitles"}
                changed = True
        if row or previous:
            output.append(dict(row or previous, t0=a, t1=b))
    return output if changed else track
