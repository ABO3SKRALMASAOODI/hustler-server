"""Measure and treat pixels of the image playing on a Studio canvas."""
import hashlib
import json
from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageOps

import inpaint


def picture(path):
    with Image.open(path) as im:
        rgba = np.array(ImageOps.exif_transpose(im).convert("RGBA"))
    return cv2.cvtColor(rgba[:, :, :3], cv2.COLOR_RGB2BGR), rgba[:, :, 3]


def detect(path, scope):
    frame, _ = picture(path)
    height, width = frame.shape[:2]
    mask = inpaint._line_mask(frame)
    contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
    found = []
    for contour in contours:
        x, y, w, h = cv2.boundingRect(contour)
        if scope == "captions" and (y < height / 2 or w < .15 * width):
            continue
        if scope == "watermark" and w > .35 * width:
            continue
        found.append(dict(x=round(x/width, 4), y=round(y/height, 4),
                          w=round(w/width, 4), h=round(h/height, 4)))
    return sorted(found, key=lambda r: (r['y'], r['x']))


def treat(ctx, source, specs):
    import agent_tools as tools
    asset, error = tools._resolve_media_asset(ctx, source, ("image_ref",))
    if error:
        raise ValueError(error)
    digest = hashlib.sha256(json.dumps([source, specs], sort_keys=True).encode()).hexdigest()[:24]
    key = f"generated/{ctx.project_id}/region-{digest}.png"
    if ctx.db.run(tools.dbx.asset_by_key, ctx.project_id, key):
        return key
    frame, alpha = picture(tools._asset_local_path(ctx, asset))
    height, width = frame.shape[:2]
    for spec in specs:
        r = inpaint._Region(spec, width, height)
        region = frame[r.by0:r.by1, r.bx0:r.bx1]
        mode = spec.get("mode")
        if mode == "black":
            region[:] = 0
        elif mode == "blur":
            region[:] = cv2.GaussianBlur(region, (0, 0), max(2, min(region.shape[:2])/8))
        elif mode == "pixelate":
            h, w = region.shape[:2]
            small = cv2.resize(region, (max(1,w//10), max(1,h//10)), interpolation=cv2.INTER_AREA)
            region[:] = cv2.resize(small, (w,h), interpolation=cv2.INTER_NEAREST)
        else:
            band = r.crop(frame)
            r.repaint = inpaint.REPAINT_VERSION
            band[:] = inpaint._repaint(band, r.repaint_mask(band), r, rng=np.random.default_rng(0))
    path = Path(ctx.workdir) / f"region-{digest}.png"
    Image.fromarray(np.dstack((cv2.cvtColor(frame, cv2.COLOR_BGR2RGB), alpha))).save(path)
    tools.storage.upload_file(str(path), key, "image/png")
    ctx.db.run(tools.dbx.insert_asset, ctx.project_id, "image_ref", key, width=width, height=height,
               bytes_=path.stat().st_size, meta={"source": source, "generated": True})
    return key


def apply(ctx, edl, specs):
    from timeline import program_blocks
    by_id = {i["id"]: i for i in edl["inserts"]}
    output, affected = [], 0
    for block in program_blocks(edl):
        item = by_id[block["id"]]
        lo, hi = block["out_start"], block["out_end"]
        cuts = {lo, hi}
        for spec in specs:
            cuts.update(float(spec[k]) for k in ("start", "end")
                        if spec.get(k) is not None and lo < float(spec[k]) < hi)
        edges = sorted(cuts)
        for n, (a, b) in enumerate(zip(edges, edges[1:])):
            active = [s for s in specs if (s.get("start") is None or s["start"] < b)
                      and (s.get("end") is None or s["end"] > a)]
            part = dict(item, at_output_s=a, duration_s=round(b-a, 3))
            if n:
                part["id"] = f"{item['id']}_region_{n}"
                while part["id"] in by_id:
                    part["id"] += "_"
            if active:
                part["asset_key"] = treat(ctx, item["asset_key"], active)
                affected += 1
            output.append(part)
    if not affected:
        return "The region window is outside the photo programme."
    return ctx.write_edl(dict(edl, inserts=output), f"Applied regions to {affected} photo interval(s)")
